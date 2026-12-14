"""Program invariants independent of model accuracy and evaluation gold."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import hashlib
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from app.services import semantic_parser_core as frozen, semantic_assembly as assembly, semantic_constraints as c
from app.services import semantic_task_parser as adapter
from app.services.session_memory import TTLSessionMemoryStore
from app.agent.state import initialize_state,mark_parsed
from app.agent.planner import plan_next_step


def assemble(raw,query,context=None):
    diagnostics={'current_date':'2028-02-28','rejected_fields':[]}
    parsed,sources,status=assembly.assemble(raw,query,context or {},diagnostics=diagnostics)
    return parsed,sources,status,diagnostics


def frame(intent='evaluate',action='modify',**values):
    return {'action':action,'intent':intent,'values':values,'z_evidence':{}}


def base(**changes):
    return {'intent':'evaluate','location':'河池','date':'2028-02-29','start_time':'08:00','end_time':'10:00','task_type':'inspection',**changes}


def test_system_prompt_schema_options_are_still_byte_identical():
    assert hashlib.sha256(Path(frozen.__file__).read_bytes()).hexdigest()=='04fb07b4e53117daab86cdc3d6210dda22fade2179a04f46fc28cc3c5523897b'


def test_explicit_intent_change_and_candidate_role_are_preserved():
    parsed,_,status,_=assemble(frame('compare_task',places=['玉林','梧州'],candidates=['玉林','梧州']),
                              '候选改为玉林与梧州再比选',{'intent':'recommend_task','current_task_id':'trusted'})
    assert status=='ready' and parsed['intent']=='compare_task' and parsed['locations']==['玉林','梧州']
    assert parsed['task_id']=='trusted'
    assert 'candidate_locations' not in parsed


def test_task_record_candidates_do_not_become_fresh_request_parameters():
    context={'intent':'recommend_task','current_task_id':'trusted','candidate_locations':['玉林','梧州']}
    p,_,status,_=assemble(frame('recommend_task','task',candidates=['玉林','梧州']),'给当前任务找些窗口，不要选定',context)
    assert status=='ready' and set(p)=={'intent','task_id','missing_fields'}


def test_confirmed_request_constraint_can_be_inherited_in_same_route():
    context={'intent':'recommend_task','current_task_id':'trusted','candidate_locations':['玉林','梧州'],'_request_fields':['candidate_locations']}
    p,sources,status,_=assemble(frame('recommend_task','modify'),'保持候选条件重新推荐',context)
    assert status=='ready' and p['candidate_locations']==['玉林','梧州'] and sources['candidate_locations']=='context'


@pytest.mark.parametrize('intent,query',[
    ('knowledge','防城港无人机有哪些规定'),('recommend','推荐执行窗口，地点和日期还没定'),
])
def test_undecided_marker_does_not_invent_unmentioned_type_constraint(intent,query):
    p,_,_,_=assemble(frame(intent,'new',kind='undecided'),query)
    assert 'task_type' not in p['missing_fields']


def test_modify_without_previous_state_keeps_explicit_intent():
    parsed,_,status,_=assemble(frame(place='钦州',day='2028-02-29',start='08:00',end='10:00',kind='survey'),
                              '地点改为钦州，明天08:00到10:00航测')
    assert status=='ready' and parsed['intent']=='evaluate' and parsed['location']=='钦州'


def test_retry_joins_comparison_components_before_comparing():
    context=base(intent='compare',locations=['百色','桂林']);context.pop('location')
    parsed,sources,status,_=assemble(frame('compare','retry',place='百色',places=['桂林'],day=context['date'],start='08:00',end='10:00',kind='inspection'),
                                    '按原条件重试',context)
    assert status=='ready' and parsed['locations']==['百色','桂林'] and sources['locations']=='context'


def test_comparison_time_patch_does_not_require_inherited_places_in_query():
    context=base(intent='compare',locations=['百色','桂林']);context.pop('location')
    parsed,sources,status,_=assemble(frame('compare',place='百色',places=['百色','桂林'],day='2028-03-01',start='13:00',end='15:00'),
                                    '时间改到后天13:00到15:00',context)
    assert status=='ready' and parsed['date']=='2028-03-01' and sources['locations']=='context'


def test_candidate_subset_echo_cannot_remove_unmentioned_inherited_places():
    ctx=base(intent='create_task',candidate_locations=['河池','来宾']);ctx.pop('location')
    parsed,sources,status,_=assemble(frame('create_task',place='河池',candidates=['来宾']),
                                    '主地点定河池，备选继续保留',ctx)
    assert status=='ready' and parsed['candidate_locations']==['河池','来宾'] and sources['candidate_locations']=='context'


def test_unmentioned_date_echo_cannot_overwrite_confirmed_date():
    parsed,_,status,_=assemble(frame(place='柳州',day='2028-02-28'),'只把地点改成柳州',base())
    assert status=='ready' and parsed['date']=='2028-02-29'


def test_pending_type_reply_can_be_assembled_as_continuation():
    ctx=base(intent='create_task',pending_task_intent='create_task',_pending_fields=['task_type']);ctx.pop('task_type')
    parsed,_,status,d=assemble(frame('create_task','new',place='河池',day='2028-02-28',start='08:00',end='10:00',kind='survey'),
                               '确定做航测',ctx)
    assert status=='ready' and d['effective_action']=='modify' and parsed['date']=='2028-02-29'


@pytest.mark.parametrize('quote,field,wanted',[
    ('未来两天','scan_hours',Decimal(48)),('接下来的一天','scan_hours',Decimal(24)),
    ('至少连续九十分钟','min_window_hours',Decimal('1.5')),
    ('连续一小时三十分','min_window_hours',Decimal('1.5')),
    ('连续时长改成三个小时','min_window_hours',Decimal(3)),
    ('三个小时','min_window_hours',Decimal(3)),('连续半个小时','min_window_hours',Decimal('0.5')),
])
def test_quantity_normalization_is_typed_and_unit_aware(quote,field,wanted):
    assert c.selected_quantity(quote,field)==wanted


def test_unit_conversion_uses_evidence_not_model_hour_guess():
    raw=frame('recommend','new',place='北海',horizon=2,kind='inspection')
    raw['z_evidence']={'horizon':'未来两天'}
    p,_,status,_=assemble(raw,'推荐北海未来两天的巡检窗口')
    assert status=='ready' and p['scan_hours']==48 and p['date']=='2028-02-28'


def test_wrong_evidence_slot_can_still_supply_a_verified_duration():
    raw=frame('recommend','new',place='北海',day='2028-02-29',kind='inspection')
    raw['z_evidence']={'horizon':'连续四小时'}
    p,_,status,_=assemble(raw,'推荐北海明天的巡检窗口，连续四小时')
    assert status=='ready' and p['min_window_hours']==4


@pytest.mark.parametrize('text', ['连续0小时','至少连续九十分钟','连续一小时三十分'])
def test_unusable_explicit_constraint_never_disappears_into_ready(text):
    p,_,status,d=assemble(frame('recommend','new',place='北海',day='2028-02-29',kind='inspection'),
                         '推荐北海明天的窗口，'+text)
    assert status=='needs_clarification' and 'min_window_hours' in p['missing_fields'] and not d['state_commit']


def test_omitted_duration_is_not_fabricated_but_blocks_execution():
    p,_,status,_=assemble(frame('recommend','new',place='北海',day='2028-02-29',kind='inspection'),
                         '推荐北海明天的窗口，至少连续四小时')
    assert status=='needs_clarification' and 'min_window_hours' not in p


def test_date_qualifier_and_missing_repeated_evidence_are_normalized():
    raw=frame('knowledge','new',place='河池',as_of='2028-02-27',kind='inspection')
    raw['z_evidence']={'place':'河池','kind':'巡检','as_of':'截至2028年2月27日'}
    p,_,status,_=assemble(raw,'截至2028年2月27日，河池巡检报备规定')
    assert status=='ready' and p['as_of']=='2028-02-27' and p['city']=='河池'
    raw['z_evidence'].pop('as_of')
    p,_,status,_=assemble(raw,'截至2028年2月27日，河池巡检报备规定')
    assert status=='ready' and p['as_of']=='2028-02-27' and p['city']=='河池'


def test_weekday_conversion_crosses_year_boundary():
    assert c.normalize_date('下周五','2025-12-28')=='2026-01-02'


@pytest.mark.parametrize('invented_date',['2028-02-28','undecided'])
def test_unrequested_policy_date_cannot_create_a_clarification(invented_date):
    raw=frame('knowledge','new',place='河池',as_of=invented_date,kind='cruise')
    raw['z_evidence']={'kind':'巡航'}
    p,_,status,d=assemble(raw,'河池的无人机巡航政策是什么',base())
    assert status=='ready' and 'as_of' not in p and not p['missing_fields']
    assert any(x['reason']=='unrequested_policy_date' for x in d['rejected_fields'])


@pytest.mark.parametrize('query', ['截至2028年2月27日河池巡航政策是什么','截至上次我说的日期河池巡航政策是什么'])
def test_explicit_policy_cutoff_still_requires_verified_date(query):
    raw=frame('knowledge','new',place='河池',as_of='2028-02-28',kind='cruise')
    raw['z_evidence']={'kind':'巡航'}
    p,_,status,_=assemble(raw,query)
    assert status=='needs_clarification' and 'as_of' in p['missing_fields']


def test_period_default_does_not_override_explicit_clock():
    assert c.period_window('明天上午巡检')==('06:00','12:00')
    assert c.period_window('明天上午九点到十点') is None


@pytest.mark.parametrize('query',[
    '创建钦州的巡检任务，然后评估适飞条件',
    '先对比百色和桂林，随后在合适地点建一项任务',
    '推荐任务窗口并且替我选最好的那个',
    '创建两个无人机任务',
    '创建任务甲，随后创建任务乙',
])
def test_explicit_multi_operation_or_task_request_is_not_silently_reduced(query):
    assert c.request_scope_issues(query,frame('create_task','new'))


@pytest.mark.parametrize('query,intent',[
    ('创建一个用于评估通信设备的巡检任务','create_task'),
    ('不要选择窗口，只推荐可用时段','recommend'),
    ('解释创建任务并评估的SOP','knowledge'),
    ('起飞前检查这张任务','preflight_check_task'),
])
def test_scope_guard_keeps_single_or_knowledge_requests(query,intent):
    assert not c.request_scope_issues(query,frame(intent,'task'))


@pytest.mark.parametrize('query', ['我要第0个窗口','选择第九十九个窗口','第二个或者第三个窗口还没定'])
def test_selector_checks_trusted_catalog_before_planning(query):
    raw=frame('select_task_window','task',rank=1)
    p,_,status,_=assemble(raw,query,{'current_task_id':'trusted','last_recommended_windows':[{'rank':1},{'rank':2},{'rank':3}]})
    assert status=='needs_clarification' and p['task_id']=='trusted' and 'window_rank' not in p


def test_clarification_retains_known_task_and_only_asks_for_rank():
    p,_,status,_=assemble(frame(None,'clarify'),'第二个或者第三个窗口还没定',
                         {'current_task_id':'trusted','last_recommended_windows':[{'rank':1},{'rank':2},{'rank':3}]})
    assert status=='needs_clarification' and p['intent']=='select_task_window' and p['missing_fields']==['window_rank']


def test_bad_frame_never_earns_business_rejection():
    with pytest.raises(frozen.ParseFailure):assemble({'action':'made-up','values':{}},'创建两个任务')


def test_failed_patch_is_separate_from_last_confirmed_state(monkeypatch):
    store=TTLSessionMemoryStore();original=base(intent='recommend',scan_hours=24,min_window_hours=2)
    store.set('s',{**original,adapter.STATE_KEY:deepcopy(original)},user_id='u')
    reference=datetime(2028,2,28,12,tzinfo=ZoneInfo('Asia/Shanghai'))
    monkeypatch.setattr(adapter,'_generate',lambda *args:frame('recommend',duration=None))
    result=adapter.parse_request('连续时长改成零小时，其他不变',context=original,reference_time=reference)
    adapter.save_context(store,session_id='s',user_id='u',query='连续时长改成零小时，其他不变',intent=result.intent,parsed=result.parsed,metadata=result.semantic_validation)
    saved=store.get('s',user_id='u')
    assert saved[adapter.STATE_KEY]==original
    draft=adapter.build_parser_context(saved)
    assert 'min_window_hours' not in draft and draft['_pending_fields']==['min_window_hours']
    state=mark_parsed(initialize_state('连续时长改成零小时'),intent=result.intent,parsed=result.parsed,
                      missing_fields=result.semantic_validation['missing_fields'],parser_metadata=result.semantic_validation)
    assert plan_next_step(state).action.value=='ask_clarification'
    monkeypatch.setattr(adapter,'_generate',lambda *args:frame('recommend',duration=3))
    repaired=adapter.parse_request('三个小时',context=draft,reference_time=reference)
    assert repaired.semantic_validation['missing_fields']==[] and repaired.parsed['min_window_hours']==3
    adapter.save_context(store,session_id='s',user_id='u',query='三个小时',intent=repaired.intent,parsed=repaired.parsed,metadata=repaired.semantic_validation)
    saved=store.get('s',user_id='u')
    assert '_semantic_pending' not in saved and saved[adapter.STATE_KEY]['min_window_hours']==3
