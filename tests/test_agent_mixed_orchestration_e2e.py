from unittest.mock import patch
import json

import httpx
import pytest

from app.agent import (
    AgentLoopResult,
    AgentPlanAction,
    ToolResult,
    build_agent_fallback_output,
    build_clarification_message,
    default_tool_registry,
    mark_completed,
    mark_needs_clarification,
    plan_next_step,
    record_tool_result,
)
from app.services.profile_memory import ProfileMemory
from app.services.session_memory import TTLSessionMemoryStore
from app.services.task_orchestrator import orchestrate_task_query
from app.services.weather.client import HttpClient


def _run_with_planner_only(self, state, context):
    plan = plan_next_step(state)
    if plan.action == AgentPlanAction.ASK_CLARIFICATION:
        message = build_clarification_message(plan.missing_fields)
        clarified = mark_needs_clarification(state, plan.missing_fields, message=message)
        return AgentLoopResult(
            success=True,
            final_state=clarified,
            message=message,
            output=build_agent_fallback_output(state=clarified, message=message),
            requires_clarification=True,
            last_plan=plan,
            plans=[plan],
        )

    if plan.action == AgentPlanAction.CALL_TOOL:
        tool_result = ToolResult(
            success=True,
            tool_name=str(plan.tool_name),
            data={
                "tool_name": plan.tool_name,
                "tool_input": plan.tool_input,
                "metadata": plan.metadata,
            },
        )
        completed = record_tool_result(state, tool_name=str(plan.tool_name), tool_result=tool_result)
        completed = mark_completed(completed, message="done")
        return AgentLoopResult(
            success=True,
            final_state=completed,
            message="done",
            output={
                "tool_results": {
                    str(plan.tool_name): tool_result.model_dump(mode="json"),
                }
            },
            last_plan=plan,
            plans=[plan],
        )

    completed = mark_completed(state, message=plan.reason)
    return AgentLoopResult(success=True, final_state=completed, message=plan.reason, output={}, last_plan=plan, plans=[plan])


def _run_query(query: str, *, session_id: str = "session-1", store: TTLSessionMemoryStore | None = None):
    active_store = store or TTLSessionMemoryStore()
    with patch.dict("os.environ", {"AGENT_RUNTIME_MODE": "loop", "NL_PARSER_MODE": "rule"}, clear=False), patch(
        "app.services.task_orchestrator.session_memory_store",
        active_store,
    ), patch(
        "app.services.task_orchestrator.get_or_create_user_profile",
        return_value=ProfileMemory(user_id="user-1", default_location="广州", default_task_type="inspection"),
    ), patch(
        "app.services.task_orchestrator.AgentLoop.run",
        _run_with_planner_only,
    ), patch(
        "app.services.task_orchestrator.update_profile_from_parsed",
    ), patch(
        "app.services.task_orchestrator._with_conversation_record",
        side_effect=lambda **kwargs: kwargs["response"],
    ):
        return orchestrate_task_query(query, session_id=session_id, user_id="user-1")


def _tool_results(response):
    return response.result["tool_results"]


def test_mixed_orchestration_evaluate_uses_risk_tool():
    response = _run_query("深圳明天下午2点到5点适合做无人机巡检吗")

    assert response.intent == "evaluate"
    assert list(_tool_results(response)) == ["evaluate_flight_risk"]
    assert response.agent_runtime["plan_actions"] == ["call_tool"]


def test_mixed_orchestration_recommend_uses_recommend_tool():
    response = _run_query("广州未来72小时什么时候最适合航测")

    assert response.intent == "recommend"
    assert list(_tool_results(response)) == ["recommend_flight_windows"]


def test_mixed_orchestration_compare_uses_compare_tool():
    response = _run_query("深圳、广州和珠海明天下午哪个更适合低空巡航")

    assert response.intent == "compare"
    assert list(_tool_results(response)) == ["compare_flight_locations"]


def test_mixed_orchestration_history_skips_rag_and_uses_history_tool():
    response = _run_query("查一下我上次深圳任务记录")
    result = _tool_results(response)["query_user_history"]["data"]

    assert response.intent == "history"
    assert list(_tool_results(response)) == ["query_user_history"]
    assert result["metadata"]["rag_decision"] == "skip_rag"


def test_mixed_orchestration_knowledge_uses_rag_tool():
    response = _run_query("深圳无人机巡检政策有什么要注意")
    result = _tool_results(response)["query_knowledge_snippets"]["data"]

    assert response.intent == "knowledge"
    assert list(_tool_results(response)) == ["query_knowledge_snippets"]
    assert result["metadata"]["rag_decision"] == "use_rag"


@pytest.fixture
def agent_api(api_client, api_session_factory, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_RUNTIME_MODE", "loop")
    monkeypatch.setenv("NL_PARSER_MODE", "rule")
    monkeypatch.setenv("KNOWLEDGE_RETRIEVER", "bm25")
    monkeypatch.setenv("KNOWLEDGE_SOURCE_PATH", "data/knowledge/advice_rules.json")
    monkeypatch.setattr("app.services.bm25_knowledge_store.DEFAULT_INDEX_DIR", tmp_path)
    monkeypatch.setattr("app.services.task_orchestrator.session_memory_store", TTLSessionMemoryStore())
    monkeypatch.setattr("app.services.profile_memory.SessionLocal", api_session_factory)
    monkeypatch.setattr("app.services.conversation_history.SessionLocal", api_session_factory)
    monkeypatch.setattr("app.services.agent_trace.SessionLocal", api_session_factory)
    return api_client


def _login(client, username):
    credentials = {"username": username, "password": "agent-workflow-test-password"}
    assert client.post("/auth/register", json=credentials).status_code == 201
    token = client.post("/auth/login", json=credentials).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("parser_mode", ["rule", "hybrid"])
def test_agent_query_passes_original_question_and_city_to_rag(agent_api, monkeypatch, parser_mode):
    monkeypatch.setenv("NL_PARSER_MODE", parser_mode)
    headers = _login(agent_api, "rag-query-test")
    query = "深圳无人机作业报备政策有哪些注意事项？"

    with (
        patch("app.services.task_orchestrator.parse_natural_language_request_with_llm") as llm_parser,
        patch.object(default_tool_registry, "call", wraps=default_tool_registry.call) as call_tool,
    ):
        response = agent_api.post("/agent/query", json={"query": query}, headers=headers)

    llm_parser.assert_not_called()
    assert response.status_code == 200
    payload = response.json()
    assert payload["intent"] == "knowledge"
    assert payload["parsed"]["city"] == "深圳"
    tool_name, tool_input = call_tool.call_args.args
    assert tool_name == "query_knowledge_snippets"
    assert tool_input["query"] == query
    assert tool_input["city"] == "深圳"
    result = payload["result"]["tool_results"]["query_knowledge_snippets"]["data"]
    from app.services import rag_ef1b
    if rag_ef1b.enabled():
        assert result["retrieval_metadata"]["pipeline"] == "ef1b"
        assert result["retrieval_metadata"]["retriever"] == "hybrid"
    search_text = result["retrieval_metadata"]["attempts"][0]["query"]
    assert search_text == query
    assert result["retrieval_metadata"]["constraint_sources"]["city"] == "user_input"
    assert result["snippets"][0]["id"] == "policy-shenzhen-airspace-check-001"


def test_knowledge_city_stays_in_its_session_and_does_not_fill_flight_location(agent_api):
    owner_headers = _login(agent_api, "knowledge-owner")
    other_headers = _login(agent_api, "knowledge-other")
    for headers in (owner_headers, other_headers):
        assert agent_api.patch("/users/me/profile", json={"default_location": "深圳"}, headers=headers).status_code == 200

    for query, expected_city, source, headers in (
        ("广州，报备政策", "广州", "user_input", owner_headers),
        ("政策", "广州", "session", owner_headers),
        ("政策", "深圳", "profile", other_headers),
        ("改成深圳", "深圳", "user_input", owner_headers),
    ):
        response = agent_api.post("/agent/query", json={"query": query, "session_id": "same-id"}, headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["intent"] == "knowledge"
        assert payload["agent_runtime"]["context_merge"]["field_sources"]["city"] == source
        data = payload["result"]["tool_results"]["query_knowledge_snippets"]["data"]
        assert payload["parsed"]["city"] == expected_city
        assert data["retrieval_metadata"]["constraint_sources"]["city"] == source

    evaluation = agent_api.post(
        "/agent/query", json={"query": "明天下午能飞吗", "session_id": "same-id"}, headers=owner_headers
    ).json()
    assert evaluation["intent"] == "evaluate"
    assert evaluation["agent_runtime"]["plan_actions"] == ["ask_clarification"]
    assert "location" not in evaluation["parsed"]


def test_knowledge_query_clarifies_city_and_keeps_the_original_topic(agent_api):
    headers = _login(agent_api, "knowledge-clarification")
    first = agent_api.post("/agent/query", json={"query": "本地报备政策", "session_id": "policy"}, headers=headers).json()
    assert first["agent_runtime"]["plan_actions"] == ["ask_clarification"]
    second = agent_api.post("/agent/query", json={"query": "深圳", "session_id": "policy"}, headers=headers).json()
    assert second["success"] is True
    data = second["result"]["tool_results"]["query_knowledge_snippets"]["data"]
    assert "报备政策" in data["retrieval_metadata"]["attempts"][0]["query"]
    assert data["snippets"][0]["id"] == "policy-shenzhen-airspace-check-001"


def test_knowledge_llm_parser_passes_evidenced_constraints_through_agent_api(agent_api, monkeypatch):
    headers = _login(agent_api, "knowledge-llm-evidence")
    monkeypatch.setenv("NL_PARSER_MODE", "llm")
    monkeypatch.setattr("app.services.llm_task_parser.is_llm_enabled", lambda: True)
    monkeypatch.setattr("app.services.llm_task_parser.generate_text", lambda **kwargs: json.dumps({
        "intent": "knowledge", "city": "深圳", "as_of": "2026-11-20",
        "knowledge_evidence": {"city": "深圳", "as_of": "2026年11月20日"},
    }))
    query = "深圳2026年11月20日的报备政策"
    response = agent_api.post("/agent/query", json={"query": query}, headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert payload["parser_source"] == "llm"
    data = payload["result"]["tool_results"]["query_knowledge_snippets"]["data"]
    assert data["retrieval_metadata"]["attempts"][0]["query"] == query
    assert payload["parsed"]["as_of"] == "2026-11-20"
    assert any(item["id"] == "policy-shenzhen-airspace-check-001" for item in data["snippets"])


@pytest.mark.parametrize("query", ["ZXQ734电池循环寿命 FAQ", "无人机电池寿命有哪些规定？"])
def test_knowledge_no_answer_remains_explicit_through_agent_api(agent_api, query):
    headers = _login(agent_api, "knowledge-no-answer")
    response = agent_api.post("/agent/query", json={"query": query}, headers=headers)
    assert response.status_code == 200
    data = response.json()["result"]["tool_results"]["query_knowledge_snippets"]["data"]
    assert data["retrieval_status"] == "fallback"
    assert data["snippets"] == data["advice"] == []
    assert data["retrieval_metadata"]["reason_code"] in {"insufficient_relevance", "no_candidates", "no_applicable_knowledge"}


def test_create_task_merges_profile_defaults_before_checking_missing_fields(agent_api):
    headers = _login(agent_api, "create-with-profile")
    profile = {"default_task_type": "inspection", "default_start_time": "14:00", "default_end_time": "17:00"}
    assert agent_api.patch("/users/me/profile", json=profile, headers=headers).status_code == 200

    response = agent_api.post(
        "/agent/query", json={"query": "帮我创建一个深圳湾明天任务", "session_id": "create"}, headers=headers
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    sources = payload["agent_runtime"]["context_merge"]["field_sources"]
    task = payload["result"]["tool_results"]["create_mission_task"]["data"]
    assert (task["start_time"], task["end_time"], task["task_type"]) == ("14:00", "17:00", "inspection")
    assert sources["start_time"] == sources["end_time"] == sources["task_type"] == "profile"

    pending = agent_api.post(
        "/agent/query", json={"query": "帮我创建一个明天任务", "session_id": "create"}, headers=headers
    ).json()
    assert pending["success"] is False
    assert pending["agent_runtime"]["plan_actions"] == ["ask_clarification"]
    assert "任务地点" in pending["message"]

    completed = agent_api.post(
        "/agent/query", json={"query": "深圳湾9点到11点测绘", "session_id": "create"}, headers=headers
    ).json()
    assert completed["success"] is True
    assert completed["intent"] == "create_task"
    sources = completed["agent_runtime"]["context_merge"]["field_sources"]
    task = completed["result"]["tool_results"]["create_mission_task"]["data"]
    assert (task["location"], task["start_time"], task["end_time"], task["task_type"]) == (
        "深圳湾", "09:00", "11:00", "survey"
    )
    assert sources["date"] == "session"
    assert sources["start_time"] == sources["end_time"] == sources["task_type"] == "user_input"


@pytest.mark.parametrize(
    ("save_function", "warning"),
    [("_save_context", "会话上下文保存失败"), ("update_profile_from_parsed", "用户偏好更新失败")],
)
def test_committed_task_is_returned_when_ancillary_save_fails(agent_api, save_function, warning):
    headers = _login(agent_api, "task-save-failure-test")
    request = {"query": "帮我创建一个深圳湾明天下午2点到3点巡检任务", "session_id": "task-save-fault"}
    with patch(f"app.services.task_orchestrator.{save_function}", side_effect=RuntimeError("save failed")) as save:
        response = agent_api.post("/agent/query", json=request, headers=headers)

    assert response.status_code == 200
    assert save.call_count == 1
    payload = response.json()
    assert payload["success"] is True
    assert payload["agent_runtime"]["fallback_used"] is False
    assert any(warning in item for item in payload["warnings"])
    task = payload["result"]["tool_results"]["create_mission_task"]["data"]
    listing = agent_api.get("/tasks", headers=headers).json()
    assert listing["total"] == 1
    assert listing["items"][0]["id"] == task["id"]


@pytest.mark.parametrize(
    ("fault", "attempts", "error_code"),
    [("timeout", 2, "WeatherRequestError"), ("invalid_json", 1, "WeatherResponseError"),
     ("invalid_hour", 1, "WeatherResponseError")],
)
def test_weather_tool_failure_consumes_only_client_retry_budget(agent_api, monkeypatch, fault, attempts, error_code):
    headers = _login(agent_api, "weather-recovery-test")
    monkeypatch.setenv("QWEATHER_API_KEY", "test-only")
    monkeypatch.setenv("QWEATHER_MAX_RETRIES", "2")
    monkeypatch.setenv("QWEATHER_RETRY_BACKOFF_SECONDS", "0")
    hourly_calls = 0

    def weather_transport(request):
        if request.url.path.endswith("/lookup"):
            return httpx.Response(200, json={"code": "200", "location": [
                {"id": "fixed", "name": "深圳", "lat": "22.54", "lon": "114.05"}
            ]})
        if request.url.path.endswith("/72h"):
            nonlocal hourly_calls
            hourly_calls += 1
            if fault == "timeout":
                raise httpx.ReadTimeout("test timeout", request=request)
            if fault == "invalid_json":
                return httpx.Response(200, text="invalid JSON")
            return httpx.Response(200, json={"code": "200", "hourly": [{"temp": "20"}]})
        raise AssertionError(request.url.path)

    original_init = HttpClient.__init__

    def install_transport(self, **kwargs):
        original_init(self, **kwargs)
        self._client.close()
        self._client = httpx.Client(transport=httpx.MockTransport(weather_transport))

    monkeypatch.setattr(HttpClient, "__init__", install_transport)
    response = agent_api.post("/agent/query", json={"query": "深圳明天下午2点到3点能飞吗"}, headers=headers)

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["agent_runtime"]["fallback_used"] is False
    assert payload["fallback"]["recovery_action"] == "fail_fast"
    assert payload["fallback"]["errors"][-1]["error_code"] == error_code
    assert hourly_calls == attempts


def test_mixed_orchestration_missing_fields_asks_clarification_and_saves_pending():
    store = TTLSessionMemoryStore()
    response = _run_query("明天下午能飞吗", store=store)
    pending = store.get("session-1", user_id="user-1")

    assert response.success is False
    assert response.intent == "evaluate"
    assert response.agent_runtime["plan_actions"] == ["ask_clarification"]
    assert "任务地点" in response.message
    assert pending["pending_task"]["missing_fields"] == ["location"]


def test_mixed_orchestration_modify_recomputes_state_from_session():
    store = TTLSessionMemoryStore()
    store.set(
        "session-1",
        {
            "intent": "evaluate",
            "location": "深圳",
            "date": "2026-08-03",
            "start_time": "13:00",
            "end_time": "18:00",
            "task_type": "inspection",
        },
        user_id="user-1",
    )

    response = _run_query("地点改成广州", store=store)
    result = _tool_results(response)["evaluate_flight_risk"]["data"]

    assert response.intent == "evaluate"
    assert result["tool_input"]["location"] == "广州"
    assert result["tool_input"]["date"] == "2026-08-03"
    assert response.agent_runtime["context_merge"]["modified_fields"] == ["location"]


def test_ef1b_real_rerank_through_agent(agent_api):
    from app.services import rag_ef1b

    if not rag_ef1b.enabled():
        pytest.skip("requires the optional Docker BGE runtime")
    headers = _login(agent_api, "ef1b-knowledge")
    query = "知识库，打雷闪电的时候，出发时间是不是该往后挪？"
    response = agent_api.post("/agent/query", json={"query": query, "session_id": "ef1b"}, headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert payload["intent"] == "knowledge" and payload["success"], payload.get("message")
    data = payload["result"]["tool_results"]["query_knowledge_snippets"]["data"]
    assert data["retrieval_metadata"]["pipeline"] == "ef1b"
    assert data["snippets"], data["retrieval_metadata"]
    first = data["snippets"][0]
    assert first["metadata"]["relevance_method"] == "bge_onnx"
    assert first["id"] == "advice-thunderstorm-delay-001"
    trace = agent_api.get(f"/agent/traces/{payload['trace_id']}", headers=headers)
    assert trace.status_code == 200
    assert any(e["event_type"] == "tool_call" for e in trace.json()["events"])
