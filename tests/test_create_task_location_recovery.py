"""Recover only explicit primary locations before missing-field/semantic gates."""
import json

import pytest
from sqlalchemy import select

from app.db.models import MissionTask
from app.services.llm_task_parser import LLMParsedTaskPayload, build_parsed_task_request_from_llm_payload
from app.services.semantic_validation import recover_creation_location, SemanticConflictError
from app.services.task_orchestrator import _parse_task_query, orchestrate_task_query
from test_task_creation_idempotency import operation_factory  # noqa: F401


QUERY = "创建一个深圳2099年8月18日14:00到18:00的巡检任务，候选地点有广州和佛山"


@pytest.mark.parametrize("query,expected", [
    (QUERY, "深圳"),
    ("创建一个深圳市南山区2099年8月18日14:00到18:00的巡检任务", "深圳市南山区"),
    ("新建一个庐阳明天下午的巡检任务", "庐阳"),
    ("创建一个深圳的巡检任务", "深圳"),
    ("创建一个深圳和广州明天下午的巡检任务", None),
    ("创建一个深圳或广州明天下午的巡检任务", None),
    ("创建一个明天下午的巡检任务，候选地点有广州和佛山", None),
    ("创建一个当地明天下午的巡检任务", None),
    ("创建一个明天下午的普通巡检任务", None),
    ("不要在深圳，创建一个明天下午的巡检任务，候选地点有广州", None),
    ("创建一个下个月周末上午的巡检任务", None),
    ("不要创建深圳明天下午的巡检任务", None),
])
def test_literal_primary_location_recovery_boundaries(query, expected):
    recovery = recover_creation_location(query)
    assert (recovery or {}).get("value") == expected
    if expected:
        assert recovery["evidence"] in query and recovery["source"] == "rule"


@pytest.mark.parametrize("defer", [True, False])
@pytest.mark.parametrize("city", [None, "深圳", "广州"])
def test_model_location_omission_is_recovered_from_query_not_city(defer, city):
    payload = LLMParsedTaskPayload(intent="create_task", city=city, date="2099-08-18",
        start_time="14:00", end_time="18:00", task_type="inspection", missing_fields=["location"])
    result = build_parsed_task_request_from_llm_payload(payload, query=QUERY, defer_context_merge=defer)
    assert result.parsed["location"] == "深圳"
    assert result.parser_source == "llm"
    assert result.semantic_validation["field_recoveries"][0]["evidence"] == "深圳"
    assert not result.warnings


@pytest.mark.parametrize("mode", ["llm", "hybrid"])
@pytest.mark.parametrize("model_location", ["广州", "佛山"])
def test_nonempty_wrong_location_is_still_blocked(monkeypatch, mode, model_location):
    monkeypatch.setenv("NL_PARSER_MODE", mode)
    monkeypatch.setattr("app.services.llm_task_parser.is_llm_enabled", lambda: True)
    monkeypatch.setattr("app.services.llm_task_parser.generate_text", lambda **kw: json.dumps({
        "intent": "create_task", "location": model_location, "date": "2099-08-18",
        "start_time": "14:00", "end_time": "18:00", "task_type": "inspection"}))
    with pytest.raises(SemanticConflictError) as caught:
        _parse_task_query(QUERY, defer_context_merge=True)
    assert "location" in caught.value.missing_fields


@pytest.mark.parametrize("runtime", ["loop", "legacy"])
def test_exact_city_only_failure_creates_once_without_reasking(operation_factory, monkeypatch, runtime):
    monkeypatch.setenv("NL_PARSER_MODE", "llm")
    monkeypatch.setenv("AGENT_RUNTIME_MODE", runtime)
    monkeypatch.setattr("app.services.llm_task_parser.is_llm_enabled", lambda: True)
    calls = []

    def city_only_model(**kwargs):
        calls.append(kwargs)
        # Same omission as the observed live failure; no location property.
        return json.dumps({"intent": "create_task", "city": "深圳", "date": "2099-08-18",
            "start_time": "14:00", "end_time": "18:00", "task_type": "inspection", "missing_fields": ["location"]})

    monkeypatch.setattr("app.services.llm_task_parser.generate_text", city_only_model)
    with operation_factory() as db:
        response = orchestrate_task_query(QUERY, user_id="owner", session_id="city-only-create", db=db,
            idempotency_key="city-only-create")
        assert response.success, response.model_dump()
        check = next(c for c in response.semantic_validation["checks"] if c["field"] == "location")
        assert check["status"] == "consistent" and check["reason"] == "explicit_input_recovered"
        assert check["source"] == "rule" and check["evidence"] == "深圳"
        replay = orchestrate_task_query(QUERY, user_id="owner", session_id="city-only-create", db=db,
            idempotency_key="city-only-create")
        assert replay.success and replay.parsed["task_id"] == response.parsed["task_id"]
        tasks = db.scalars(select(MissionTask).where(MissionTask.user_id == "owner")).all()
        assert len(tasks) == 1 and tasks[0].location_text == "深圳"
        assert len(calls) == 1


@pytest.mark.parametrize("query", [
    "创建一个2099年8月18日14:00到18:00的巡检任务",
    "创建一个2099年8月18日14:00到18:00的巡检任务，候选地点有广州和佛山",
])
def test_unmentioned_primary_cannot_come_from_city_or_completed_context(query, monkeypatch):
    monkeypatch.setenv("NL_PARSER_MODE", "llm")
    monkeypatch.setattr("app.services.llm_task_parser.is_llm_enabled", lambda: True)
    monkeypatch.setattr("app.services.llm_task_parser.generate_text", lambda **kw: json.dumps({
        "intent": "create_task", "city": "深圳", "date": "2099-08-18",
        "start_time": "14:00", "end_time": "18:00", "task_type": "inspection"}))
    result = _parse_task_query(query, context={"intent": "create_task", "location": "深圳"}, defer_context_merge=True)
    assert not result.parsed.get("location")
    assert not (result.semantic_validation or {}).get("field_recoveries")
