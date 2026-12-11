"""Fixed execution paths checked only for truthful, discoverable Trace records."""

from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.agent import default_tool_registry
from app.db.models import AgentTraceEventRecord
from app.services.agent_trace import get_user_trace_detail
from app.services.run_observability import current_observation
from test_agent_observability_e2e import login, traced_agent  # noqa: F401
from trace_assertions import assert_trace_complete


def read_trace(client, headers, payload):
    trace_id = payload["trace_id"] if isinstance(payload, dict) else payload.headers["X-Trace-Id"]
    response = client.get(f"/agent/traces/{trace_id}", headers=headers)
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("intent,query", [
    ("recommend", "深圳{day}什么时候最适合航测"),
    ("compare", "深圳、广州{day}下午2点到3点哪个更适合巡检"),
    ("knowledge", "深圳无人机巡检政策有什么要注意"),
    ("explain", "为什么这次任务被判定为慎飞，解释风险规则"),
    ("history", "查一下我上次深圳任务记录"),
])
def test_remaining_basic_routes_record_actual_calls(traced_agent, intent, query):
    client, _, evaluation, state = traced_agent
    state["wind_speed"] = "5"
    headers = login(client, f"trace-route-{intent}")
    day = evaluation.split("下午")[0].removeprefix("深圳")
    # A real prior conversation makes history traversal observable too.
    if intent == "history":
        assert client.post("/agent/query", json={"query": evaluation}, headers=headers).json()["success"]
    actual_calls = []
    original = default_tool_registry.call

    def record(name, *args, **kwargs):
        actual_calls.append(name)
        return original(name, *args, **kwargs)

    with patch.object(default_tool_registry, "call", record):
        payload = client.post("/agent/query", json={"query": query.format(day=day)}, headers=headers).json()
    assert payload["intent"] == intent, payload
    assert payload["success"], payload
    trace = read_trace(client, headers, payload)
    assert_trace_complete(trace, user_id=payload["user_id"])
    assert [event["tool_name"] for event in trace["events"] if event["event_type"] == "tool_call"] == actual_calls
    if intent == "compare":
        branches = [event for event in trace["events"] if event["event_type"] == "branch"]
        assert {event["metadata"]["location"] for event in branches} == {"深圳", "广州"}
        for branch_id in {event["metadata"]["branch_id"] for event in branches}:
            assert {event["metadata"]["phase"] for event in branches if event["metadata"]["branch_id"] == branch_id} == {"started", "completed"}
        assert all(event["metadata"].get("branch_id") for event in trace["events"]
                   if event["event_type"] == "dependency" and event["metadata"].get("dependency") == "weather_http")
    if intent == "knowledge":
        assert any(event["metadata"].get("source") == "knowledge" for event in trace["events"])


def test_agent_task_five_steps_have_bidirectional_links_without_extra_versions(traced_agent):
    client, _, evaluation, state = traced_agent
    state["wind_speed"] = "5"
    headers = login(client, "trace-five-steps")
    day = evaluation.split("下午")[0].removeprefix("深圳")
    traces, conversations = [], []
    task_id = None
    for version, query in enumerate([
        f"创建一个深圳{day}下午2点到3点巡检任务", "评估一下这个任务", "给这个任务推荐窗口，至少连续1小时",
        "选择第一个窗口", "执行前复核这个任务",
    ], start=1):
        payload = client.post("/agent/query", json={"query": query, "session_id": "five-steps"}, headers=headers).json()
        assert payload["success"], payload
        task_id = task_id or payload["parsed"]["task_id"]
        trace = read_trace(client, headers, payload)
        assert_trace_complete(trace, user_id=payload["user_id"], task_id=task_id)
        traces.append(payload["trace_id"])
        conversations.append(payload["conversation_id"])
        detail = client.get(f"/tasks/{task_id}", headers=headers).json()
        assert detail["version"] == version
        assert set(traces) <= set(detail["trace_ids"])
        assert set(conversations) <= set(detail["conversation_ids"])


def test_direct_task_entries_and_failures_expose_queryable_traces(traced_agent):
    client, _, evaluation, state = traced_agent
    state["wind_speed"] = "5"
    headers = login(client, "trace-direct")
    day = evaluation.split("下午")[0].removeprefix("深圳")
    created = client.post("/tasks", json={"title": "Trace task", "location": "深圳", "date": day,
        "start_time": "14:00", "end_time": "15:00", "task_type": "inspection"}, headers=headers)
    assert created.status_code == 201
    task_id = created.json()["id"]
    user_id = client.get("/auth/me", headers=headers).json()["id"]
    assert_trace_complete(read_trace(client, headers, created), user_id=user_id, task_id=task_id)
    for suffix, body in [("evaluate", {}), ("recommend", {}), ("select-window", {"rank": 1}), ("preflight-check", {})]:
        version = client.get(f"/tasks/{task_id}", headers=headers).json()["version"]
        response = client.post(f"/tasks/{task_id}/{suffix}", json={"expected_version": version, **body}, headers=headers)
        assert response.status_code == 200, response.json()
        assert response.headers["X-Trace-Persistence"] == "saved"
        trace = read_trace(client, headers, response)
        assert_trace_complete(trace, user_id=user_id, task_id=task_id)
        assert not any(event["event_type"] in {"parse", "plan"} for event in trace["events"])
    conflict = client.post(f"/tasks/{task_id}/evaluate", json={"expected_version": 1}, headers=headers)
    assert conflict.status_code == 409
    assert_trace_complete(read_trace(client, headers, conflict), user_id=user_id, task_id=task_id)
    for suffix, changes in [("", {"title": "Trace task updated"}), ("/status", {"status": "cancelled"})]:
        version = client.get(f"/tasks/{task_id}", headers=headers).json()["version"]
        changed = client.patch(f"/tasks/{task_id}{suffix}", json={"expected_version": version, **changes}, headers=headers)
        assert changed.status_code == 200, changed.json()
        assert_trace_complete(read_trace(client, headers, changed), user_id=user_id, task_id=task_id)
    stranger = login(client, "trace-stranger")
    assert client.get(f"/agent/traces/{created.headers['X-Trace-Id']}", headers=stranger).status_code == 404


def test_dependency_attempts_and_actual_occurrence_survive_batch_save(traced_agent, monkeypatch):
    occurred_at = datetime(2020, 1, 2, 3, 4, 5, 123456, tzinfo=timezone.utc)

    class EventClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return occurred_at.astimezone(tz) if tz else occurred_at.replace(tzinfo=None)

    # Verify the captured instant survives persistence without depending on
    # Windows wall-clock resolution separating capture and INSERT timestamps.
    monkeypatch.setattr("app.agent.trace.datetime", EventClock)
    client, _, evaluation, state = traced_agent
    state["fault"] = "timeout"
    headers = login(client, "trace-attempts")
    payload = client.post("/agent/query", json={"query": evaluation}, headers=headers).json()
    trace = read_trace(client, headers, payload)
    assert_trace_complete(trace, user_id=payload["user_id"])
    starts = [event for event in trace["events"] if event["event_type"] == "dependency" and event["metadata"]["phase"] == "started"]
    assert len(starts) == len(state["calls"]) == 3
    assert [event["metadata"]["attempt"] for event in starts] == [1, 1, 2]
    assert [event["input_summary"]["endpoint"] for event in starts] == state["calls"]
    assert any(event["metadata"].get("error_type") == "ReadTimeout" for event in trace["events"])
    assert datetime.fromisoformat(starts[0]["occurred_at"]) == occurred_at
    assert occurred_at.replace(tzinfo=None) < datetime.fromisoformat(starts[0]["created_at"]).replace(tzinfo=None)


def test_post_processing_exception_still_saves_a_single_terminal_event(traced_agent):
    client, factory, evaluation, _ = traced_agent
    headers = login(client, "trace-postprocessing")
    captured = []

    def fail(_):
        captured.append(current_observation().trace_id)
        raise RuntimeError("injected after business execution")

    with patch("app.services.knowledge_runtime_control.finalize_orchestrator_knowledge", fail), pytest.raises(RuntimeError) as failure:
        client.post("/agent/query", json={"query": evaluation}, headers=headers)
    assert failure.value.trace_headers["X-Trace-Id"] == captured[0]
    with factory() as db:
        event = db.scalar(select(AgentTraceEventRecord).where(AgentTraceEventRecord.trace_id == captured[0]))
        trace = get_user_trace_detail(db=db, trace_id=captured[0], user_id=event.user_id).model_dump(mode="json")
    assert_trace_complete(trace, user_id=event.user_id)
    assert trace["outcome"] == "failed"


def test_direct_trace_save_failure_is_explicit_after_business_commit(traced_agent):
    client, _, _, _ = traced_agent
    headers = login(client, "trace-direct-save-failure")
    with patch("app.services.agent_trace.record_trace_events", side_effect=RuntimeError("injected trace storage failure")):
        response = client.post("/tasks", json={"title": "Committed without trace"}, headers=headers)
    assert response.status_code == 201
    assert response.headers["X-Trace-Persistence"] == "failed"
    assert client.get(f"/agent/traces/{response.headers['X-Trace-Id']}", headers=headers).status_code == 404
    detail = client.get(f"/tasks/{response.json()['id']}", headers=headers).json()
    assert detail["version"] == 1 and detail["trace_ids"] == []


@pytest.mark.parametrize("fault", ["missing_final", "duplicate_final", "foreign_user", "broken_sequence", "missing_result"])
def test_contract_rejects_corrupted_records(traced_agent, fault):
    client, _, evaluation, _ = traced_agent
    headers = login(client, "trace-contract")
    payload = client.post("/agent/query", json={"query": evaluation}, headers=headers).json()
    trace = deepcopy(read_trace(client, headers, payload))
    if fault == "missing_final":
        trace["events"].pop()
    elif fault == "duplicate_final":
        trace["events"].append(deepcopy(trace["events"][-1]))
        trace["events"][-1]["step_index"] = len(trace["events"])
    elif fault == "foreign_user":
        trace["events"][0]["user_id"] = "foreign"
    elif fault == "broken_sequence":
        trace["events"][0]["step_index"] = 2
    else:
        trace["events"] = [event for event in trace["events"] if event["event_type"] != "tool_result"]
        for index, event in enumerate(trace["events"], start=1):
            event["step_index"] = index
    trace["event_count"] = len(trace["events"])
    with pytest.raises(AssertionError):
        assert_trace_complete(trace, user_id=payload["user_id"])
