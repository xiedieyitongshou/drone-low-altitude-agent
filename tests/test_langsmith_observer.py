"""Fixed local requests and a fake sink only. No developer credentials required."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import pytest

from app.agent.executor import ToolExecutor
from app.agent.planner import AgentPlan, AgentPlanAction
from app.agent.state import AgentState
from app.agent.tools import ToolExecutionContext
from app.services import langsmith_observer as observer
from app.services import langsmith_transport as transport
from app.services.run_observability import (
    measure_stage, observe_run, record_model_usage, trace_context, trace_dependency,
)
from test_agent_observability_e2e import login, traced_agent  # noqa: F401


@pytest.fixture
def batches(monkeypatch):
    captured = []
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("LANGSMITH_AGENT_ENVIRONMENT", "development")
    monkeypatch.setenv("NL_PARSER_STRATEGY", "legacy")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "fake-for-local-tests")
    monkeypatch.setenv("LANGSMITH_THREAD_SECRET", "test-only-" * 5)
    monkeypatch.setattr(observer.dispatcher, "submit", captured.append)
    return captured


def metadata(run):
    return run["extra"]["metadata"]


def query(client, headers, text, session=None):
    response = client.post("/agent/query", json={"query": text, "session_id": session}, headers=headers)
    assert response.status_code == 200
    return response.json()


def test_turns_context_and_isolation(traced_agent, batches):
    client, _, _, state = traced_agent
    owner = login(client, "dev-owner")
    other = login(client, "dev-other")
    session = "SENTINEL-session"
    first = query(client, owner, "明天下午2点到3点能飞吗", session)
    assert not first["success"] and not state["calls"]
    assert batches[0][0]["outputs"]["outcome"] == "clarification"
    assert all(run["run_type"] != "tool" for run in batches[0])
    second = query(client, owner, "深圳", session)
    assert second["success"] and batches[1][0]["outputs"]["outcome"] == "success"
    third = query(client, owner, "地点改成广州", session)
    assert third["success"]
    merge = batches[2][0]["outputs"]
    assert merge["modified_fields"] == ["location"]
    assert merge["field_sources"]["start_time"] == merge["field_sources"]["end_time"] == "session"
    assert merge["invalidated_tools"] == ["evaluate_flight_risk", "query_knowledge_snippets"]
    fourth = query(client, other, "明天下午2点到3点能飞吗", session)
    assert len(batches) == 4
    for runs, body in zip(batches, (first, second, third, fourth), strict=True):
        root = runs[0]
        assert [run for run in runs if "parent_run_id" not in run] == [root]
        assert root["outputs"]["persistence_status"] == "saved"
        assert all(run["trace_id"] == root["id"] for run in runs)
        assert all(metadata(run)["local_trace_id"] == body["trace_id"] for run in runs)
        assert all(metadata(run)["thread_id"] == metadata(root)["thread_id"] for run in runs)
    assert len({metadata(runs[0])["local_trace_id"] for runs in batches}) == 4
    threads = [metadata(runs[0])["thread_id"] for runs in batches]
    assert threads[0] == threads[1] == threads[2] != threads[3]
    assert client.get(f"/agent/traces/{second['trace_id']}", headers=other).status_code == 404
    assert client.get(f"/agent/traces/{second['trace_id']}", headers=owner).status_code == 200
    wire = json.dumps(batches, ensure_ascii=False)
    assert not any(value in wire for value in (session, "深圳", "广州", "明天", "dev-owner"))


def test_parallel_branches(traced_agent, batches):
    client, _, evaluation, state = traced_agent
    state["wind_speed"] = "5"
    day = evaluation.split("下午")[0].removeprefix("深圳")
    body = query(client, login(client, "dev-compare"), f"深圳、广州{day}下午2点到3点哪个更适合巡检")
    assert body["success"]
    runs, = batches
    nodes = {run["id"]: run for run in runs}
    branches = [run for run in runs if run["name"] == "location_branch"]
    assert len(branches) == len({metadata(run)["branch_id"] for run in branches}) == 2
    weather = [run for run in runs if run["name"] == "weather_http"]
    assert len(weather) == len(state["calls"]) > 0
    for branch in branches:
        assert nodes[branch["parent_run_id"]]["name"] == "compare_flight_locations"
        attempts = [run for run in weather if run["parent_run_id"] == branch["id"]]
        assert attempts and all(metadata(run)["branch_id"] == metadata(branch)["branch_id"] for run in attempts)
    assert {run["parent_run_id"] for run in weather} == {branch["id"] for branch in branches}
    assert "thread_id" not in metadata(runs[0])


def test_weather_retries_and_degradation(traced_agent, batches):
    client, _, evaluation, state = traced_agent
    owner = login(client, "dev-retries")
    state["fault"] = "timeout"
    failed = query(client, owner, evaluation)
    assert not failed["success"]
    runs, = batches
    assert runs[0]["outputs"]["outcome"] == "failed"
    calls = [run for run in runs if run["name"] == "weather_http"]
    assert len(calls) == len(state["calls"]) == 3
    assert [run["inputs"]["attempt"] for run in calls] == [1, 1, 2]
    assert [run["outputs"]["success"] for run in calls] == [True, False, False]
    tool = next(run for run in runs if run["run_type"] == "tool")
    assert tool["error"] == failed["fallback"]["error_code"]
    state["fault"] = None
    with patch("app.agent.loop.plan_next_step", return_value=AgentPlan(
            action=AgentPlanAction.FALLBACK, reason="SENTINEL")):
        assert query(client, owner, evaluation)["success"]
    assert batches[1][0]["outputs"]["degradation_reason"] == "fallback"
    assert batches[1][0]["outputs"]["fallback_code"] == "AGENT_PLAN_FALLBACK"
    assert metadata(batches[1][0])["outcome"] == "degraded"


def test_llm_usage_once(traced_agent, batches, monkeypatch):
    client, _, _, _ = traced_agent
    for key, value in {"NL_PARSER_MODE": "llm", "LLM_ENABLED": "true", "LLM_PROVIDER": "openai_compatible",
                       "LLM_MODEL": "test-model", "LLM_API_KEY": "test-only", "LLM_BASE_URL": "https://llm.invalid"}.items():
        monkeypatch.setenv(key, value)

    def post(request):
        return httpx.Response(200, request=request, json={
            "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14, "raw": "SENTINEL"},
            "choices": [{"message": {"content": json.dumps({
                "intent": "knowledge", "city": "深圳", "knowledge_evidence": {"city": "深圳"}})}}]})

    monkeypatch.setattr("app.services.llm_client.httpx", SimpleNamespace(
        Client=lambda **kwargs: httpx.Client(transport=httpx.MockTransport(post), **kwargs),
        HTTPError=httpx.HTTPError, HTTPStatusError=httpx.HTTPStatusError))
    assert query(client, login(client, "dev-model"), "深圳报备政策")["success"]
    runs, = batches
    model, = [run for run in runs if run["run_type"] == "llm"]
    assert metadata(model)["ls_model_name"] == "test-model"
    assert metadata(model)["ls_provider"] == "openai_compatible"
    assert model["outputs"]["usage_metadata"] == {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}
    assert next(run for run in runs if run["id"] == model["parent_run_id"])["name"] == "parser"
    assert "SENTINEL" not in json.dumps(runs)


def test_guardrail_no_executed_tool(batches):
    with observe_run(user_id="dev", session_id=None) as observation:
        result = ToolExecutor().execute(tool_name="query_user_history", tool_input={"user_id": "another"},
                                        state=AgentState(query="private", user_id="dev"),
                                        context=ToolExecutionContext(user_id="dev", role="user"))
        assert not result.success and result.error_code == "TOOL_USER_SCOPE_VIOLATION"
        observation.finish(outcome="failed", error_code=result.error_code)
    runs, = batches
    assert len(runs) == 1 and runs[0]["outputs"]["denied"]
    assert runs[0]["outputs"]["denied_tool"] == "query_user_history"


def test_timeout_freezes_late_branch(batches):
    entered, release = Event(), Event()

    def late():
        with trace_context(branch_id=str(uuid4()), location="SENTINEL"):
            with trace_dependency("weather_http", attempt=1):
                entered.set()
                assert release.wait(5)
            with measure_stage("knowledge"):
                pass

    with ThreadPoolExecutor(max_workers=1) as pool:
        with observe_run(user_id="dev", session_id=None) as observation:
            with observe_run(user_id="dev", session_id=None, reuse_existing=True) as reused:
                assert observation is reused
                with measure_stage("tool", tool_name="compare_flight_locations") as details:
                    task = pool.submit(copy_context().run, late)
                    assert entered.wait(2)
                    details.update(success=False, error_code="TOOL_TIMEOUT")
            observation.finish(outcome="success")
            observation.finish(outcome="failed", error_code="REQUEST_DEADLINE_EXCEEDED", replace_unpersisted=True)
        before = json.dumps(batches)
        release.set()
        task.result(timeout=2)
    assert json.dumps(batches) == before
    runs, = batches
    assert len(runs) == 4 and runs[0]["error"] == "REQUEST_DEADLINE_EXCEEDED"
    assert all(node["error"] == "interrupted" for node in runs[2:])


def test_semantic_adapter_preserves_source_diff_and_native_usage(batches, monkeypatch):
    from app.services import semantic_task_parser as parser
    from app.utils.timezone import now_in_app_timezone

    for key, value in {"PARSER_LLM_ENABLED": "true", "PARSER_LLM_PROVIDER": "ollama",
                       "PARSER_LLM_MODEL": "local-test", "PARSER_LLM_BASE_URL": "https://llm.invalid"}.items():
        monkeypatch.setenv(key, value)
    frame = {"action": "modify", "intent": "evaluate", "values": {"place": "广州"}}
    old = {"intent": "evaluate", "location": "深圳", "date": "2028-02-28",
           "start_time": "08:00", "end_time": "10:00", "task_type": "inspection"}

    def post(client, url, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "message": {"content": json.dumps(frame)}, "prompt_eval_count": 7, "eval_count": 4})

    monkeypatch.setattr(httpx.Client, "post", post)
    with observe_run(user_id="dev", session_id="demo") as obs:
        with measure_stage("parser"):
            result = parser.parse_request("地点改成广州，其他不变", context=old, reference_time=now_in_app_timezone())
        merge = parser.merge_final_candidate(result, prior_context=old)
        assert merge.parsed == result.parsed and merge.parsed["location"] == "广州"
        assert merge.modified_fields == ["location"] and merge.field_sources["start_time"] == "session"
        assert "evaluate_flight_risk" in merge.invalidated_tools
        obs.finish(outcome="success")
    runs, = batches
    model, = [run for run in runs if run["run_type"] == "llm"]
    assert metadata(model)["ls_provider"] == "ollama"
    assert model["outputs"]["usage_metadata"] == {"input_tokens": 7, "output_tokens": 4}
    assert [run["name"] for run in runs] == ["agent.query", "parser", "llm", "context_merge"]


def test_sdk_wire_has_only_safe_fields(batches, monkeypatch):
    pytest.importorskip("langsmith")
    import requests

    session_id = str(uuid4())
    calls = []

    def send(session, request, **kwargs):
        assert kwargs["allow_redirects"] is False
        calls.append(request)
        response = requests.Response()
        response.request = request
        response.status_code = 200
        response._content = json.dumps({"environments": [
            {"environment": "PRODUCTION", "tracer_session_id": str(uuid4())},
            {"environment": "DEVELOPMENT", "tracer_session_id": session_id},
        ]}).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")
    monkeypatch.setenv("LANGSMITH_AGENT_ID", "drone-low-altitude-agent")
    monkeypatch.setenv("LANGSMITH_AGENT_ENVIRONMENT", "development")
    secret = "SENTINEL"
    with observe_run(user_id=secret, session_id=secret, tenant_id=secret) as obs:
        obs.start(input_payload={"prompt": secret})
        obs.emit("parse", metadata={"intent": secret, "headers": secret})
        obs.emit("state_update", metadata={"source": "context_merge",
                 "field_sources": {secret: secret, "location": secret},
                 "invalidated_tools": [secret], "modified_fields": [secret]})
        obs.emit("plan", tool_name=secret, output_payload={"action": secret, "args": secret})
        with measure_stage("tool", tool_name=secret) as tool:
            tool.update(success=False, error_code=secret)
            with trace_dependency("llm", input_payload=secret, model=secret, provider=secret) as details:
                record_model_usage(details, {"usage": {"prompt_tokens": -1, "completion_tokens": secret}})
                details.update(raw=secret, http_status=secret)
            with pytest.raises(RuntimeError, match=secret):
                with trace_dependency("weather_http", attempt=secret, input_payload={"location": secret}):
                    raise RuntimeError(secret)
        obs.finish(outcome="failed", error_code=secret, metadata={"warnings": [secret]})
    sink = transport.DevelopmentSink()
    sink.send(batches[0])
    assert [r.method for r in calls] == ["GET", "POST"]
    assert calls[-1].url == "https://api.smith.langchain.com/api/v1/runs/batch"
    payload = json.loads(calls[-1].body)
    assert secret not in json.dumps(payload)
    assert "fake-for-local-tests" not in json.dumps(payload)
    assert payload == {"post": [dict(run, session_id=session_id) for run in batches[0]], "patch": []}
    assert "usage_metadata" not in payload["post"][2]["outputs"]
    sink.client.close()
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://offsite.invalid")
    with pytest.raises(ValueError):
        transport.DevelopmentSink().send(batches[0])
    assert len(calls) == 2


def test_disabled_configuration_and_thread_boundaries(batches, monkeypatch):
    for tenant in ("one", "two"):
        with observe_run(user_id="dev", session_id="sample", tenant_id=tenant) as obs:
            obs.finish(outcome="success")
    assert metadata(batches[0][0])["thread_id"] != metadata(batches[1][0])["thread_id"]
    with observe_run(user_id="dev", session_id=" ") as obs:
        obs.finish(outcome="success")
    assert "thread_id" not in metadata(batches[-1][0])
    for key, value in [("LANGSMITH_TRACING", "false"), ("LANGSMITH_THREAD_SECRET", ""),
                       ("APP_ENV", "production"), ("LANGSMITH_AGENT_ENVIRONMENT", "production"),
                       ("LANGSMITH_API_KEY", "")]:
        with monkeypatch.context() as mp:
            mp.setenv(key, value)
            with observe_run(user_id="dev", session_id="demo") as obs:
                obs.finish(outcome="success")
            assert obs.closed
    assert len(batches) == 3


def test_registered_tool_outside_primary_routes_and_unknown_name(batches):
    with observe_run(user_id="test", session_id=None) as obs:
        with measure_stage("tool", tool_name="recommend_alternative_windows"):
            pass
        with measure_stage("tool", tool_name="SENTINEL") as details:
            details.update(success=False, error_code="TOOL_NOT_FOUND")
        obs.finish(outcome="failed", error_code="TOOL_NOT_FOUND")
    assert [run["name"] for run in batches[0]] == ["agent.query", "recommend_alternative_windows", "other"]
    assert "SENTINEL" not in json.dumps(batches)


@pytest.mark.parametrize("fault", [None, ConnectionError, ImportError, RuntimeError, 401, 429])
def test_transport_failure_never_replays_or_changes_task(traced_agent, batches, monkeypatch, fault):
    from app.db.models.mission_task import MissionTask

    client, factory, evaluation, _ = traced_agent
    owner = login(client, "dev-task")
    other = login(client, "dev-foreign")
    dispatcher = transport.Dispatcher()
    monkeypatch.setattr(observer, "dispatcher", dispatcher)
    monkeypatch.setattr(transport, "_warned", set())
    sdk = Mock()
    dispatcher.sink.client = sdk
    dispatcher.sink.session_id = str(uuid4())
    if fault in (401, 429):
        sdk.request_with_retries.return_value.status_code = fault
    elif fault:
        sdk.request_with_retries.side_effect = fault("SENTINEL")
    else:
        monkeypatch.setenv("LANGSMITH_TRACING", "false")
    day = evaluation.split("下午")[0].removeprefix("深圳")
    body = query(client, owner, f"创建一个深圳{day}下午2点到3点巡检任务", "create")
    assert body["success"] and body["agent_runtime"]["trace_persistence_status"] == "saved"
    assert dispatcher.drain(2)
    assert sdk.request_with_retries.call_count == int(bool(fault))
    with factory() as db:
        task = db.query(MissionTask).one()
        assert task.id == body["parsed"]["task_id"] and task.version == 1
    url = f"/agent/traces/{body['trace_id']}"
    assert client.get(url, headers=other).status_code == 404
    assert client.get(url, headers=owner).json()["outcome"] == "success"
    if fault:
        assert transport._warned
        if fault is ImportError:
            assert transport._warned == {"optional SDK unavailable"}


def test_worker_never_blocks_or_hides_the_original_error(monkeypatch, batches):
    started, release = Event(), Event()
    dispatcher = transport.Dispatcher()
    monkeypatch.setattr(observer, "dispatcher", dispatcher)

    def slow_send(runs):
        started.set()
        release.wait(5)
        raise RuntimeError("SENTINEL")

    monkeypatch.setattr(dispatcher.sink, "send", slow_send)
    original = ValueError("private")
    try:
        with pytest.raises(ValueError) as caught:
            with observe_run(user_id="test", session_id=None) as obs:
                obs.finish(outcome="failed", error_code="TOOL_TIMEOUT")
                raise original
        assert caught.value is original and started.wait(1)
        assert not dispatcher.drain(0.01)
    finally:
        release.set()
    assert dispatcher.drain(2)
    monkeypatch.setattr(dispatcher, "submit", Mock(side_effect=RuntimeError("broken exporter")))
    with pytest.raises(ValueError) as caught:
        with observe_run(user_id="test", session_id=None):
            raise original
    assert caught.value is original
