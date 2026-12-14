"""Integration boundaries: frozen assembly, actual planner and actual Session store."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.services import semantic_task_parser as parser
from app.services import semantic_parser_core as core
from app.services.nl_parser import NaturalLanguageParseError
from app.services.session_memory import TTLSessionMemoryStore
from app.agent.state import initialize_state, mark_parsed
from app.agent.planner import plan_next_step

REFERENCE = datetime(2026, 12, 13, 12, tzinfo=ZoneInfo('Asia/Shanghai'))


@pytest.fixture(autouse=True)
def semantic_settings(monkeypatch):
    monkeypatch.setenv('NL_PARSER_STRATEGY', 'semantic_v1')
    monkeypatch.setenv('NL_PARSER_MODE', 'llm')
    monkeypatch.setenv('LLM_ENABLED', 'true')
    monkeypatch.setenv('LLM_PROVIDER', 'deepseek')
    monkeypatch.setenv('LLM_MODEL', 'unchanged-main-model')
    monkeypatch.setenv('LLM_API_KEY', 'test-not-a-real-key')


def infer(monkeypatch, query, frame, context=None):
    monkeypatch.setattr(parser, '_generate', lambda *args: frame)
    return parser.parse_request(query, context=context, reference_time=REFERENCE)


def test_core_is_the_exact_previously_optimized_implementation():
    assert hashlib.sha256(Path(core.__file__).read_bytes()).hexdigest() == '04fb07b4e53117daab86cdc3d6210dda22fade2179a04f46fc28cc3c5523897b'


def test_real_entrypoint_skips_legacy_location_rewrites(monkeypatch):
    from app.services import task_orchestrator as orch
    query = '为白银创建明天上午的测绘任务，备选天水'
    frame = {'action': 'new', 'intent': 'create_task', 'values': {'place': '白银', 'candidates': ['天水'], 'day': '2026-12-14', 'start': '06:00', 'end': '12:00', 'kind': 'survey'}}
    seen = []
    monkeypatch.setattr(parser, '_generate', lambda q, *args: seen.append(q) or frame)
    monkeypatch.setattr(orch, 'validate_model_candidate', Mock(side_effect=AssertionError('No second semantic veto')))
    result = orch._parse_task_query(query, defer_context_merge=True)
    assert seen == [query]
    assert result.parsed['location'] == '白银'
    assert result.parsed['candidate_locations'] == ['天水']
    assert result.parser_source == parser.CONTRACT


def test_modify_and_new_use_the_previous_assembly_policy(monkeypatch):
    old = {'intent': 'evaluate', 'location': '宝鸡', 'date': '2026-12-14', 'start_time': '08:00', 'end_time': '10:00', 'task_type': 'inspection', 'current_task_id': 'trusted-task'}
    result = infer(monkeypatch, '只改成航测，其余保持', {'action': 'modify', 'intent': 'evaluate', 'values': {'kind': 'survey'}}, old)
    assert result.parsed['location'] == '宝鸡'
    assert result.parsed['task_type'] == 'survey'
    assert 'task_id' not in result.parsed
    merged = parser.merge_final_candidate(result)
    assert merged.parsed == result.parsed
    assert merged.field_sources['location'] == 'session'
    new = infer(monkeypatch, '新建银川任务', {'action': 'new', 'intent': 'create_task', 'values': {'place': '银川'}}, old)
    assert 'date' not in new.parsed
    assert 'task_type' in new.semantic_validation['missing_fields']


def test_undecided_is_not_refilled_from_profile_or_old_state(monkeypatch):
    result = infer(monkeypatch, '类型还没决定', {'action': 'modify', 'intent': 'create_task', 'values': {'kind': 'undecided'}},
                   {'intent': 'create_task', 'location': '武威', 'task_type': 'inspection'})
    assert 'task_type' not in parser.merge_final_candidate(result).parsed
    assert 'task_type' in result.semantic_validation['missing_fields']


def test_knowledge_side_question_keeps_the_actual_active_context(monkeypatch):
    store = TTLSessionMemoryStore()
    old = {'intent': 'recommend', 'location': '张掖', 'date': '2026-12-14', 'task_type': 'survey', 'scan_hours': 36}
    store.set('sid', old, user_id='u')
    result = infer(monkeypatch, '航测报备有什么要求', {'action': 'new', 'intent': 'knowledge', 'values': {'kind': 'survey'}, 'z_evidence': {'kind': '航测'}}, old)
    parser.save_context(store, session_id='sid', user_id='u', query='航测报备有什么要求', intent=result.intent, parsed=result.parsed, metadata=result.semantic_validation)
    assert parser.build_parser_context(store.get('sid', user_id='u')) == old


def test_pending_context_is_saved_and_consumed_without_gold(monkeypatch):
    store = TTLSessionMemoryStore()
    first = infer(monkeypatch, '建立庆阳明天的巡检任务，时间待定', {'action': 'new', 'intent': 'create_task', 'values': {'place': '庆阳', 'day': '2026-12-14', 'kind': 'inspection'}})
    parser.save_context(store, session_id='sid', user_id='u', query='建立庆阳明天的巡检任务，时间待定', intent=first.intent, parsed=first.parsed, metadata=first.semantic_validation)
    context = parser.build_parser_context(store.get('sid', user_id='u'))
    assert context['pending_task_intent'] == 'create_task'
    assert 'task_title' not in context
    second = infer(monkeypatch, '下午一点至三点', {'action': 'modify', 'intent': 'create_task', 'values': {'start': '13:00', 'end': '15:00'}}, context)
    assert second.parsed['location'] == '庆阳'
    assert second.semantic_validation['missing_fields'] == []
    state = mark_parsed(initialize_state('下午一点至三点', user_id='u'), intent=second.intent, parsed=second.parsed,
                        missing_fields=[], parser_metadata=second.semantic_validation)
    assert plan_next_step(state).action.value == 'call_tool'


def test_irrelevant_does_not_replace_trusted_session(monkeypatch):
    store = TTLSessionMemoryStore()
    original = {'intent': 'evaluate', 'location': '酒泉'}
    store.set('sid', original, user_id='u')
    result = infer(monkeypatch, '写一首诗', {'action': 'irrelevant', 'intent': None, 'values': {}}, original)
    parser.save_context(store, session_id='sid', user_id='u', query='写一首诗', intent=result.intent, parsed=result.parsed, metadata=result.semantic_validation)
    assert store.get('sid', user_id='u') == original


def test_execution_default_does_not_pollute_model_fields(monkeypatch):
    result = infer(monkeypatch, '无人机报备有什么通用要求', {'action': 'new', 'intent': 'knowledge', 'values': {}})
    state = mark_parsed(initialize_state('无人机报备有什么通用要求', user_id='u'), intent=result.intent, parsed=result.parsed,
                        missing_fields=[], parser_metadata=result.semantic_validation)
    plan = plan_next_step(state)
    assert plan.action.value == 'call_tool'
    assert plan.tool_input['task_type'] == 'cruise'
    assert 'task_type' not in state.task_draft


@pytest.mark.parametrize('provider,base,expected', [('ollama', 'http://127.0.0.1:11434', '/api/chat'), ('deepseek', 'https://api.deepseek.com', '/chat/completions')])
def test_both_provider_transports_use_frozen_prompt_and_schema(monkeypatch, provider, base, expected):
    monkeypatch.setenv('PARSER_LLM_PROVIDER', provider)
    monkeypatch.setenv('PARSER_LLM_BASE_URL', base)
    monkeypatch.setenv('PARSER_LLM_MODEL', 'selected-parser-model')
    sent = []
    frame = {'action': 'irrelevant', 'intent': None, 'values': {}}
    def post(client, url, **kw):
        body = json.loads(kw['content']); sent.append((url, body))
        data = {'message': {'content': json.dumps(frame)}, 'done_reason': 'stop'} if provider == 'ollama' else {'choices': [{'message': {'content': json.dumps(frame)}, 'finish_reason': 'stop'}]}
        return httpx.Response(200, json=data, request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx.Client, 'post', post)
    assert parser._generate('无关输入', {}, REFERENCE) == frame
    url, body = sent[0]
    assert url.endswith(expected)
    assert body['messages'][0]['content'] == core.PROMPT
    assert json.loads(body['messages'][1]['content'])['output_schema'] == core.output_schema()
    assert body['model'] == 'selected-parser-model'
    if provider == 'ollama': assert body['format'] == core.output_schema()
    else: assert body['response_format'] == {'type': 'json_object'}


def test_transport_failure_is_distinct_from_business_clarification(monkeypatch):
    monkeypatch.setattr(parser, '_generate', Mock(side_effect=RuntimeError('provider unavailable')))
    with pytest.raises(NaturalLanguageParseError) as exc:
        parser.parse_request('请求评估', reference_time=REFERENCE)
    assert exc.value.semantic_validation['error_kind'] == 'transport'


def test_fabricated_task_identity_is_rejected(monkeypatch):
    with pytest.raises(NaturalLanguageParseError):
        infer(monkeypatch, '评估这个任务', {'action': 'task', 'intent': 'evaluate_task', 'values': {'task_id': 'invented'}}, {'current_task_id': 'real'})


def test_disabled_parser_never_calls_provider(monkeypatch):
    monkeypatch.setenv('PARSER_LLM_ENABLED', 'false')
    post = Mock(side_effect=AssertionError('Disabled model must not be called'))
    monkeypatch.setattr(httpx.Client, 'post', post)
    with pytest.raises(RuntimeError, match='disabled'):
        parser._generate('输入', {}, REFERENCE)
    post.assert_not_called()


def test_selection_binds_only_trusted_window_identity(monkeypatch):
    result = infer(monkeypatch, '选第二个', {'action': 'task', 'intent': 'select_task_window', 'values': {'rank': 2}},
                   {'current_task_id': 'real', 'search_id': 'search-real', 'last_recommended_windows': [
                       {'rank': 2, 'window_id': 'window-real', 'recommendation_id': 'recommendation-real'}]})
    assert result.parsed['window_id'] == 'window-real'
    assert result.parsed['recommendation_id'] == 'recommendation-real'
    assert result.parsed['search_id'] == 'search-real'


def test_new_task_completion_clears_previous_search_and_version():
    store = TTLSessionMemoryStore()
    store.set('sid', {'intent': 'recommend_task', 'current_task_id': 'old', 'current_task_version': 8,
                      'search_id': 'stale', 'search_revision': 3}, user_id='u')
    parser.save_context(store, session_id='sid', user_id='u', query='建立新任务', intent='create_task',
                        parsed={'location': '敦煌', 'task_id': 'new', 'current_task_version': 1},
                        metadata={'contract': parser.CONTRACT, 'action': 'new', 'status': 'ready', 'missing_fields': []})
    saved = store.get('sid', user_id='u')
    assert saved['current_task_id'] == 'new'
    assert saved['current_task_version'] == 1
    assert 'search_id' not in saved and 'search_revision' not in saved
