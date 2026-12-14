"""Program-side assembly v5; the model prompt/schema/options stay frozen."""
from copy import deepcopy
from decimal import Decimal
import math
import re

from app.services import semantic_parser_core as core
from app.services import semantic_constraints as constraints


def allowed(intent):
    from app.agent.business_routes import get_business_route
    route=get_business_route(intent)
    fields=set(route.required_fields+route.optional_fields) if route else set()
    return fields & (set(core.SLOT_MAP.values()) | {'task_id','city','knowledge_evidence'}) | ({'knowledge_evidence'} if intent=='knowledge' else set())


def validate_frame(raw):
    if not isinstance(raw,dict) or set(raw)-{'action','intent','values','z_evidence'}:
        raise core.ParseFailure('Unsupported response structure')
    if raw.get('action') not in {'new','modify','retry','task','irrelevant','unsupported','clarify'} or not isinstance(raw.get('values'),dict):
        raise core.ParseFailure('Invalid action or values')
    if raw.get('intent') is not None and raw.get('intent') not in core.REQUIRED:
        raise core.ParseFailure('Unsupported intent value')
    if set(raw['values'])-set(core.SLOT_MAP): raise core.ParseFailure('Unsupported semantic fields')
    if not isinstance(raw.get('z_evidence',{}),dict): raise core.ParseFailure('Invalid evidence object')
    for key,value in raw['values'].items():
        if value in (None,'null'): continue
        if key in {'places','candidates'}:
            if not isinstance(value,list) or any(not isinstance(v,str) for v in value): raise core.ParseFailure('Invalid place collection type')
        elif key in {'horizon','duration','rank'}:
            if type(value) not in (int,float) or not math.isfinite(value): raise core.ParseFailure('Invalid numeric field type')
        elif not isinstance(value,str): raise core.ParseFailure('Invalid scalar field type')


def _literal(value,query):
    return isinstance(value,str) and bool(value) and value in query


def _pending_continuation(action,intent,values,query,context):
    if action!='new' or context.get('pending_task_intent')!=intent: return action
    if re.search(r'另建|另外.{0,4}(?:任务|请求)|全新任务|新请求',query): return action
    pending=set(context.get('_pending_fields') or [])
    explicit=set()
    if values.get('kind') not in (None,'null') and 'task_type' in pending: explicit.add('task_type')
    if constraints.has_date_update(query): explicit.add('date')
    if constraints.EXPLICIT_CLOCK.search(query): explicit.update({'start_time','end_time'})
    if _literal(values.get('place'),query): explicit.add('location')
    if any(_literal(v,query) for v in (values.get('candidates') or [])): explicit.add('candidate_locations')
    return 'modify' if explicit and explicit <= pending else action


def assemble(raw,query,context,*,diagnostics=None):
    validate_frame(raw)
    diagnostics=diagnostics if diagnostics is not None else {}
    diagnostics.setdefault('rejected_fields',[])
    diagnostics.setdefault('validation_issues',[])
    diagnostics.setdefault('normalizations',[])
    problems=diagnostics['validation_issues']
    today=diagnostics['current_date']
    values={k:None if v=='null' else deepcopy(v) for k,v in raw['values'].items()}
    action=raw['action']; intent=raw.get('intent')
    action=_pending_continuation(action,intent,values,query,context)
    diagnostics['effective_action']=action
    scope=constraints.request_scope_issues(query,raw)
    if scope:
        problems.extend(scope)
        diagnostics['state_commit']=False;diagnostics['pending_allowed']=False
        return {'intent':None,'missing_fields':['intent']},{},'unsupported'
    choices=constraints.ordinals(query)
    task_id=context.get('current_task_id') or context.get('task_id')
    selection=(intent=='select_task_window' or (action=='clarify' and task_id and context.get('last_recommended_windows') and len(choices)>1))
    if selection and choices:
        if len(choices)>1:
            problems.append(constraints.issue('window_rank','ambiguous_selector','请选择一个窗口序号。',query))
        elif choices[0] <= 0 or choices[0] != choices[0].to_integral_value():
            problems.append(constraints.issue('window_rank','invalid_selector','窗口序号必须是正整数。',query))
        else:
            known={w.get('rank') for w in context.get('last_recommended_windows',[]) if isinstance(w,dict)}
            if known and int(choices[0]) not in known:
                problems.append(constraints.issue('window_rank','unknown_selector','该窗口不在当前推荐结果中，请重新选择。',query))
            elif values.get('rank') is not None and values['rank']!=int(choices[0]):
                problems.append(constraints.issue('window_rank','selector_not_grounded','识别序号与原文不一致，请确认。',query))
        if problems:
            parsed={'intent':'select_task_window','missing_fields':['window_rank']}
            sources={}
            if task_id: parsed['task_id']=task_id;sources['task_id']='context'
            else: parsed['missing_fields'].insert(0,'task_id')
            diagnostics.update(state_commit=False,pending_allowed=True)
            return parsed,sources,'needs_clarification'
    if action in {'irrelevant','unsupported','clarify'}:
        if any(v not in (None,'',[]) for v in values.values()): raise core.ParseFailure('Rejected/unclear request must not carry executable fields')
        return {'intent':None,'missing_fields':['intent']},{},action
    previous=context.get('pending_task_intent') or context.get('intent')
    if action=='retry':
        if previous and intent and intent!=previous:
            action='modify'
            diagnostics['effective_action']=action
            diagnostics['intent_transition']={'from':previous,'to':intent,'reason':'explicit_intent_overrides_retry'}
        else:
            intent=previous or intent
    elif action=='modify': intent=intent or previous
    goal=constraints.task_feasibility_evidence(query)
    if task_id and intent in {'recommend_task','compare_task','select_task_window'} and goal:
        diagnostics['intent_transition']={'from':intent,'to':'evaluate_task','reason':'task_feasibility_requires_evaluation','evidence':goal}
        intent='evaluate_task';action='modify';diagnostics['effective_action']=action
    if intent is None:
        return {'intent':None,'missing_fields':['intent']},{},'clarify'
    inherit=action in {'modify','retry'} and intent!='knowledge'
    fields=allowed(intent)
    parsed={'intent':intent};sources={}
    if inherit:
        for key in fields-{'knowledge_evidence','task_id'}:
            if key=='candidate_locations' and intent in core.TASK_ACTIONS and (intent!=previous or key not in context.get('_request_fields',[])):
                continue  # A task-record candidate list is not an API override.
            if context.get(key) not in (None,'',[]): parsed[key]=deepcopy(context[key]);sources[key]='context'
    if intent in core.TASK_ACTIONS and task_id:
        parsed['task_id']=task_id;sources['task_id']='context'
    date_spans=constraints.date_values(query,today)
    for slot,value in values.items():
        if value in (None,'',[]): continue
        key=core.SLOT_MAP[slot]
        if intent=='knowledge' and slot=='place': key='city'
        if key not in fields or key in {'scan_hours','min_window_hours'}: continue
        if key=='as_of' and intent=='knowledge' and not date_spans and not re.search(r'截至|截止|生效|版本|日期|时间',query):
            diagnostics['rejected_fields'].append({'field':key,'value':value,'reason':'unrequested_policy_date'})
            continue  # An optional date invented by the model is not a missing user constraint.
        if intent in {'compare','compare_task'} and key in {'location','locations','candidate_locations'}: continue
        if value=='undecided':
            mentions_type=bool(re.search(r'类型|种类|巡检|巡航|巡视|测绘|航测|悬停|拍摄|建模',query))
            if key=='task_type' and not mentions_type and key not in context.get('_pending_fields',[]):
                diagnostics['rejected_fields'].append({'field':key,'value':value,'reason':'unmentioned_clear'})
                continue
            parsed.pop(key,None);sources.pop(key,None)
            problems.append(constraints.issue(key,'undecided','请确认该字段。',query));continue
        if inherit and key=='date' and context.get(key) and not date_spans:
            continue  # Unmentioned dates cannot be replaced by today's date.
        if inherit and key in {'start_time','end_time'} and context.get(key) and not constraints.EXPLICIT_CLOCK.search(query) and not constraints.period_window(query):
            continue
        if key=='candidate_locations' and inherit:
            old=context.get(key) or []
            if value==old or (set(value)<=set(old) and not any(_literal(v,query) for v in value)):
                continue
        if key=='candidate_locations' and intent in core.TASK_ACTIONS and set(value)<=set(context.get(key) or []) and not any(_literal(v,query) for v in value):
            continue  # Redundant record echo is not a newly supplied constraint.
        if inherit and context.get(key)==value:
            continue
        if action=='retry':
            if context.get(key)==value: continue
            if key in {'date','start_time','end_time'}: continue
            problems.append(constraints.issue(key,'retry_change','重试条件与已确认请求不一致。',query));continue
        if key in {'location','city','candidate_locations'}:
            items=value if isinstance(value,list) else [value]
            if any(not _literal(v,query) for v in items):
                problems.append(constraints.issue(key,'ungrounded_place','请明确该地点的原文名称。',query));continue
        parsed[key]=value;sources[key]='query'
    if intent in {'compare','compare_task'}:
        original=context.get('locations') or []
        proposed=list(dict.fromkeys(([values['place']] if values.get('place') else [])+(values.get('places') or [])))
        if intent=='compare_task':
            explicit=[p for p in proposed+(values.get('candidates') or []) if _literal(p,query)]
            proposed=list(dict.fromkeys(explicit)) if explicit else (original if inherit else [])
        if proposed:
            unchanged=inherit and (set(proposed)==set(original) or (set(proposed)<=set(original) and not any(_literal(p,query) for p in proposed)))
            if unchanged: parsed['locations']=deepcopy(original);sources['locations']='context'
            elif action=='retry':
                problems.append(constraints.issue('locations','retry_change','重试地点与已确认请求不一致。',query))
            elif all(_literal(p,query) for p in proposed):
                parsed['locations']=proposed;sources['locations']='query'
            else: problems.append(constraints.issue('locations','ungrounded_place','请确认比较地点。',query))
    if intent!='knowledge':
        dates=set(value for _,value in date_spans)
        if len(dates)==1:
            normalized=next(iter(dates))
            if action!='retry' or not inherit or normalized==context.get('date'):
                parsed['date']=normalized;sources['date']='query'
            else: problems.append(constraints.issue('date','retry_change','重试日期发生变化，请确认。',query))
        elif len(dates)>1:
            problems.append(constraints.issue('date','multiple_dates','请明确任务日期或拆分跨日请求。',query))
        period=constraints.period_window(query)
        if period and {'start_time','end_time'}<=fields:
            parsed.update(start_time=period[0],end_time=period[1]);sources.update(start_time='query',end_time='query')
    if intent=='knowledge':
        evidence=raw.get('z_evidence',{});mapped={}
        for key,slot in [('city','place'),('as_of','as_of'),('task_type','kind')]:
            if key not in parsed: continue
            quote=evidence.get(slot)
            if key=='as_of': quote=constraints.date_evidence(parsed[key],quote,query,today)
            elif not _literal(quote,query) and _literal(parsed[key],query): quote=parsed[key]
            if not _literal(quote,query):
                problems.append(constraints.issue(key,'unverified_evidence','请确认该政策筛选条件。',query))
                parsed.pop(key,None);sources.pop(key,None)
            else: mapped[key]=quote
        parsed['knowledge_evidence']=mapped
    declared=constraints.quantities(query)
    evidence=raw.get('z_evidence',{})
    for key,slot in [('scan_hours','horizon'),('min_window_hours','duration')]:
        if key not in fields: continue
        given=[q for q in declared if q.field==key]
        quoted=[]
        for proof in (evidence.get(slot),evidence.get('duration'),evidence.get('horizon')):
            if _literal(proof,query):
                quantity=constraints.selected_quantity(proof,key)
                if quantity is not None: quoted.append(quantity)
        raw_value=values.get(slot)
        if not given and raw_value is not None and key in (context.get('_pending_fields') or []):
            answer=constraints.BARE_QUANTITY.fullmatch(query.strip(' ，,。！？?!'))
            if answer: quoted.append(constraints._hours(answer))
        normalized=None
        if len({q.hours for q in given})>1:
            problems.append(constraints.issue(key,'conflicting_quantity','该时长存在多个不同要求，请确认。',query))
        elif given and (raw_value is not None or quoted): normalized=given[0].hours
        elif quoted and len(set(quoted))==1: normalized=quoted[0]
        elif raw_value is not None and inherit and context.get(key)==raw_value: continue
        elif raw_value is not None and not given:
            diagnostics['rejected_fields'].append({'field':key,'value':raw_value,'reason':'not_explicitly_requested'})
        if given and raw_value is None and not quoted:
            problems.append(constraints.issue(key,'unhandled_quantity','该明确时长尚未被可靠识别，请确认。',given[0].span))
        if given and (given[0].hours<=0 or given[0].hours!=given[0].hours.to_integral_value()):
            problems.append(constraints.issue(key,'unsupported_quantity','该时长必须为正的整数小时，请修改或拆分。',given[0].span))
        if normalized is not None:
            if normalized<=0 or normalized!=normalized.to_integral_value():
                if not any(p['field']==key for p in problems): problems.append(constraints.issue(key,'unsupported_quantity','当前接口不支持该时长。',query))
            else:
                parsed[key]=int(normalized);sources[key]='query'
                if raw_value!=int(normalized): diagnostics['normalizations'].append({'field':key,'model_value':raw_value,'value':int(normalized)})
    if intent=='recommend' and any(q.field=='scan_hours' for q in declared) and not date_spans:
        parsed['date']=today;sources['date']='query'
    for clock in constraints.CLOCK.finditer(query):
        hour,minute=map(int,clock.groups())
        if hour>24 or minute>59 or (hour==24 and minute): problems.append(constraints.issue('start_time','invalid_clock','时间超出有效范围。',clock[0]))
    for problem in problems:
        parsed.pop(problem['field'],None);sources.pop(problem['field'],None)
    if 'window_rank' in parsed:
        rank=parsed['window_rank']
        if type(rank) in (int,float) and rank>0 and int(rank)==rank: parsed['window_rank']=int(rank)
        else:
            problems.append(constraints.issue('window_rank','invalid_selector','窗口序号必须是正整数。',query))
            parsed.pop('window_rank',None);sources.pop('window_rank',None)
    if 'task_type' in parsed and parsed['task_type'] not in {'cruise','inspection','hover','survey'}:
        problems.append(constraints.issue('task_type','invalid_task_type','请确认支持的任务类型。',query))
        parsed.pop('task_type',None);sources.pop('task_type',None)
    try: core.validate_values(parsed,query,sources)
    except (ValueError,TypeError) as exc:
        field='start_time' if 'time' in str(exc).lower() or 'clock' in str(exc).lower() else 'locations' if 'Comparison' in str(exc) else 'date'
        problems.append(constraints.issue(field,'invalid_value',str(exc),query));parsed.pop(field,None);sources.pop(field,None)
    missing=[k for k in core.REQUIRED[intent] if parsed.get(k) in (None,'',[])]
    missing=list(dict.fromkeys(missing+[p['field'] for p in problems]))
    parsed['missing_fields']=missing
    diagnostics.update(state_commit=not missing,pending_allowed=bool(missing))
    return parsed,sources,'needs_clarification' if missing else 'ready'
