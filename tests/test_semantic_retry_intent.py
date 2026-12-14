"""Intent transitions must preserve task identity without pinning the last tool."""
from copy import deepcopy

import pytest

from app.services import semantic_task_parser as adapter, semantic_assembly as assembly
from app.services import semantic_constraints as constraints
from app.services.session_memory import TTLSessionMemoryStore


def assemble(intent, context):
    raw={'action':'retry','intent':intent,'values':{},'z_evidence':{}}
    diagnostics={'current_date':'2028-07-11','rejected_fields':[]}
    parsed,sources,status=assembly.assemble(raw,'重新处理当前任务',context,diagnostics=diagnostics)
    return parsed,sources,status,diagnostics


def test_completed_intent_is_history_in_model_input_without_mutating_session():
    original={'intent':'recommend_task','current_task_id':'trusted-42','candidate_locations':['北海','钦州']}
    saved=deepcopy(original)
    projected=adapter.model_context(original)
    assert 'intent' not in projected and projected['previous_intent']=='recommend_task'
    assert projected['current_task_id']=='trusted-42'
    projected['candidate_locations'].clear()
    assert original==saved


def test_pending_request_remains_active_for_a_field_only_answer():
    context={'intent':'create_task','pending_task_intent':'create_task','_pending_fields':['task_type']}
    assert adapter.model_context(context)==context


@pytest.mark.parametrize('old,new',[
    ('recommend_task','evaluate_task'),('evaluate_task','recommend_task'),
    ('recommend_task','preflight_check_task'),('compare_task','evaluate_task'),
])
def test_new_explicit_operation_is_not_overwritten_by_previous_retry_route(old,new):
    context={'intent':old,'current_task_id':'trusted-42','candidate_locations':['北海','钦州'],
             '_request_fields':['candidate_locations']}
    parsed,sources,status,diagnostics=assemble(new,context)
    assert status=='ready' and parsed['intent']==new and parsed['task_id']=='trusted-42'
    assert 'candidate_locations' not in parsed
    assert diagnostics['effective_action']=='modify'
    assert sources['task_id']=='context'


@pytest.mark.parametrize('reported',[None,'recommend_task'])
def test_plain_retry_retains_the_confirmed_operation_and_request_constraints(reported):
    context={'intent':'recommend_task','current_task_id':'trusted-42','scan_hours':48,
             'min_window_hours':3,'_request_fields':['scan_hours','min_window_hours']}
    parsed,_,status,diagnostics=assemble(reported,context)
    assert status=='ready' and parsed['intent']=='recommend_task'
    assert parsed['task_id']=='trusted-42' and parsed['scan_hours']==48 and parsed['min_window_hours']==3
    assert diagnostics['effective_action']=='retry' and 'intent_transition' not in diagnostics


def test_operation_switch_without_a_trusted_task_id_must_clarify():
    parsed,_,status,diagnostics=assemble('evaluate_task',{'intent':'recommend_task'})
    assert status=='needs_clarification' and parsed['missing_fields']==['task_id']
    assert not diagnostics['state_commit']


@pytest.mark.parametrize('query',[
    '这项任务能否执行，请重新计算', '帮忙看看当前任务是否可以安全起飞',
    '这个任务能不能执行，重新算一下', '当前任务可不可以正常飞行',
])
def test_positive_feasibility_goal_cannot_execute_recommendation(query):
    raw={'action':'retry','intent':'recommend_task','values':{},'z_evidence':{}}
    parsed,_,status=assembly.assemble(raw,query,{'intent':'recommend_task','current_task_id':'trusted-42'},
                                     diagnostics={'current_date':'2028-07-11','rejected_fields':[]})
    assert status=='ready' and parsed['intent']=='evaluate_task' and parsed['task_id']=='trusted-42'


@pytest.mark.parametrize('query',[
    '不用判断任务能不能执行，继续推荐窗口', '不要问能否执行，按原条件重试推荐',
    '任务标题是“能不能执行”', '哪个窗口能否执行需要再看，先推荐窗口',
    '重新给任务推荐窗口', '不想知道任务是否可以飞行，先推荐窗口',
])
def test_negation_quotation_and_window_subject_do_not_force_task_evaluation(query):
    assert constraints.task_feasibility_evidence(query) is None


def test_completed_tool_version_updates_both_session_and_semantic_snapshot():
    store=TTLSessionMemoryStore()
    initial={'intent':'recommend_task','task_id':'trusted-42','current_task_id':'trusted-42','current_task_version':4}
    store.set('s',{**initial,adapter.STATE_KEY:deepcopy(initial)},user_id='u')
    adapter.save_context(store,session_id='s',user_id='u',query='推荐窗口',intent='recommend_task',
                         parsed={'task_id':'trusted-42','current_task_version':5,'expected_version':5},
                         metadata={'contract':'semantic_v1','status':'ready','action':'task','missing_fields':[]})
    saved=store.get('s',user_id='u')
    assert saved['current_task_version']==saved[adapter.STATE_KEY]['current_task_version']==5
    assert adapter.build_parser_context(saved)['current_task_version']==5


def test_real_conflict_invalidates_nested_versions_and_windows_without_changing_identity():
    snapshot={'intent':'recommend_task','task_id':'trusted-42','current_task_id':'trusted-42',
              'current_task_version':4,'expected_version':4,'search_id':'old-search','search_revision':2,
              'last_recommended_windows':[{'rank':1}],'last_recommendation_task_id':'trusted-42'}
    context={**snapshot,adapter.STATE_KEY:deepcopy(snapshot)}
    updated=adapter.invalidate_task_references(context)
    active=adapter.build_parser_context(updated)
    assert active['current_task_id']=='trusted-42' and active['intent']=='recommend_task'
    assert not set(active)&{'current_task_version','expected_version','search_id','search_revision','last_recommended_windows'}
    assert context[adapter.STATE_KEY]['current_task_version']==4


@pytest.mark.parametrize('intent',['evaluate_task','preflight_check_task'])
def test_feasibility_goal_preserves_an_already_compatible_evaluation_operation(intent):
    raw={'action':'task','intent':intent,'values':{},'z_evidence':{}}
    parsed,_,status=assembly.assemble(raw,'起飞前检查这个任务能否安全飞行',{'current_task_id':'trusted-42'},
                                     diagnostics={'current_date':'2028-07-11','rejected_fields':[]})
    assert status=='ready' and parsed['intent']==intent
