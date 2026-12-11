import pytest

from app.db.models import User
from app.schemas.mission_task import MissionTaskCreateRequest
from app.services.mission_task_management import create_mission_task
from app.services.task_orchestrator import orchestrate_task_query, _parse_task_query
from app.services import recommendation_search as searches
from test_task_creation_idempotency import operation_factory, operation_client, headers  # noqa: F401
from test_recommendation_search import result


@pytest.mark.parametrize("text", ["可以换地点", "允许更换地点", "同意换个地方", "可以", "好的。"])
def test_permission_reply_is_not_a_candidate_location(text):
    from app.services.recommendation_language import search_options
    assert search_options(text, followup=True) == {"allow_location_change": True}


def test_permission_prefix_preserves_actual_candidate_locations():
    from app.services.recommendation_language import search_options
    assert search_options("可以换地点，广州和佛山", followup=True) == {
        "allow_location_change": True, "candidate_locations": ["广州", "佛山"]}


@pytest.mark.parametrize("mode", ["loop", "legacy"])
def test_agent_observes_empty_result_and_resumes_only_alternatives(operation_factory, monkeypatch, mode):
    monkeypatch.setenv("AGENT_RUNTIME_MODE", mode)
    calls = []
    def provider(payload, **kw):
        calls.append(payload.location)
        return result(payload, payload.location == "广州")
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with operation_factory() as db:
        pending = orchestrate_task_query("推荐深圳2099-08-18的巡检窗口", user_id="owner", session_id="search-session", db=db, idempotency_key="agent-start")
    assert pending.agent_runtime["status"] == "needs_clarification", pending.model_dump()
    assert "是否允许换地点" in pending.message
    assert len(calls) == 1
    with operation_factory() as db:
        finished = orchestrate_task_query("可以，试试广州，时间不变", user_id="owner", session_id="search-session", db=db, idempotency_key="agent-resume")
    assert finished.success, finished.model_dump()
    final = finished.result.get("final_business_result") or finished.result
    assert final["search"]["alternative_search_count"] == 1
    assert final["recommendation"]["recommended_windows"][0]["location"] == "广州"
    assert len(calls) == 2


def test_planner_emits_second_plan_in_same_turn(operation_factory, monkeypatch):
    monkeypatch.setattr(searches, "build_recommendation_response", lambda payload, **kw: result(payload, payload.location == "广州"))
    with operation_factory() as db:
        response = orchestrate_task_query("推荐深圳2099-08-18的巡检窗口，没窗口可以去广州", user_id="owner", session_id="one-turn", db=db, idempotency_key="one-turn")
    assert response.success, response.model_dump()
    assert response.agent_runtime["plan_actions"] == ["call_tool", "call_tool", "respond_directly"]
    assert response.result["final_business_result"]["recommendation"]["recommended_windows"][0]["location"] == "广州"


def test_new_search_api_auth_followup_refresh_and_replay(operation_client, monkeypatch):
    calls = []
    def provider(payload, **kw):
        calls.append(payload.location)
        return result(payload, payload.location == "广州")
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    body = {"location": "深圳", "date": "2099-08-18", "start_time": "14:00", "end_time": "18:00"}
    assert operation_client.post("/cruise/recommend/search", json=body).status_code == 401
    first = operation_client.post("/cruise/recommend/search", json=body, headers=headers("search-http"))
    assert first.status_code == 200, first.text
    pending = first.json()
    path = f"/cruise/recommend/search/{pending['search']['search_id']}"
    assert operation_client.get(path, headers=headers(user_id="other")).status_code == 404
    continuation = {"search_revision": pending["search"]["search_revision"], "allow_location_change": True, "candidate_locations": ["广州"]}
    final = operation_client.post(f"{path}/continue", json=continuation, headers=headers("http-continue"))
    assert final.status_code == 200, final.text
    again = operation_client.post(f"{path}/continue", json=continuation, headers=headers("http-continue"))
    assert again.json() == final.json()
    assert operation_client.get(path, headers=headers()).json()["search"]["alternative_search_count"] == 1
    assert calls == ["深圳", "广州"]


def test_task_http_identity_selection_and_replay(operation_client, operation_factory, monkeypatch):
    monkeypatch.setattr(searches, "build_recommendation_response", lambda payload, **kw: result(payload, payload.location == "广州"))
    created = operation_client.post("/tasks", headers=headers("make-task"), json={"title": "Search",
        "location": "深圳", "date": "2099-08-18", "start_time": "14:00", "end_time": "18:00", "task_type": "inspection",
        "candidate_locations": ["广州"], "allow_location_change": True}).json()
    path = f"/tasks/{created['id']}"
    response = operation_client.post(f"{path}/recommend", headers=headers("task-rec"),
        json={"expected_version": created["version"], "search_enabled": True})
    assert response.status_code == 200, response.text
    final = response.json()
    window = final["recommendation"]["recommended_windows"][0]
    selection = {"expected_version": final["request"]["task_version"], "search_id": final["search"]["search_id"],
        "window_id": window["window_id"], "recommendation_id": window["recommendation_id"]}
    selected = operation_client.post(f"{path}/select-window", headers=headers("choose"), json=selection)
    assert selected.status_code == 200, selected.text
    assert selected.json()["location"] == "广州"
    assert operation_client.post(f"{path}/select-window", headers=headers("choose"), json=selection).json() == selected.json()


def test_new_task_agent_uses_new_version_then_selects_current_batch(operation_factory, monkeypatch):
    monkeypatch.setattr(searches, "build_recommendation_response", lambda payload, **kw: result(payload, payload.location == "广州"))
    with operation_factory() as db:
        created = create_mission_task(db=db, current_user=db.get(User, "owner"), payload=MissionTaskCreateRequest(
            title="Agent task", location="深圳", date="2099-08-18", start_time="14:00", end_time="18:00", task_type="inspection",
            candidate_locations=["广州"], allow_location_change=True))
    from app.services.task_orchestrator import session_memory_store
    session_memory_store.set("task-search", {"current_task_id": created.id, "current_task_version": created.version}, user_id="owner")
    with operation_factory() as db:
        recommended = orchestrate_task_query("给这个任务推荐窗口", user_id="owner", session_id="task-search", db=db, idempotency_key="task-agent-rec")
    import json
    assert recommended.success, json.dumps(recommended.model_dump(), ensure_ascii=True)
    with operation_factory() as db:
        selected = orchestrate_task_query("选择第一个窗口", user_id="owner", session_id="task-search", db=db, idempotency_key="task-agent-select")
    assert selected.success, selected.model_dump()
    data = selected.result["tool_results"]["select_mission_task_window"]["data"]
    assert data["location"] == "广州" and data["selected_window"]["location"] == "广州"


def test_explicit_permission_and_constraints_are_not_location_noise(monkeypatch):
    monkeypatch.setenv("NL_PARSER_MODE", "rule")
    parsed = _parse_task_query("推荐深圳明天14点到18点的巡检窗口，至少连续2小时，没窗口可以去广州和佛山，只要适飞")
    assert parsed.intent == "recommend"
    assert parsed.parsed["location"] == "深圳"
    assert parsed.parsed["candidate_locations"] == ["广州", "佛山"]
    assert parsed.parsed["allow_location_change"] is True
    assert parsed.parsed["risk_policy"] == "suitable_only"


@pytest.mark.parametrize("text,hours", [("三", 3), ("两", 2), ("十二", 12)])
def test_chinese_duration_remains_a_hard_constraint(monkeypatch, text, hours):
    monkeypatch.setenv("NL_PARSER_MODE", "rule")
    parsed = _parse_task_query(f"推荐深圳明天的巡检窗口，至少连续{text}小时，地点不能换")
    assert parsed.intent == "recommend"
    assert parsed.parsed["location"] == "深圳"
    assert parsed.parsed["min_window_hours"] == hours
    assert parsed.parsed["allow_location_change"] is False


def test_standalone_recommendation_does_not_leave_old_task_windows_selectable(operation_factory, monkeypatch):
    monkeypatch.setattr(searches, "build_recommendation_response", lambda payload, **kwargs: result(payload, True))
    with operation_factory() as db:
        created = create_mission_task(db=db, current_user=db.get(User, "owner"), payload=MissionTaskCreateRequest(
            title="Previous task", location="深圳", date="2099-08-18", start_time="14:00", end_time="18:00", task_type="inspection"))
    from app.services.task_orchestrator import session_memory_store
    session_memory_store.set("mixed-search", {"current_task_id": created.id, "current_task_version": created.version}, user_id="owner")
    with operation_factory() as db:
        assert orchestrate_task_query("给这个任务推荐窗口", user_id="owner", session_id="mixed-search", db=db, idempotency_key="old-task-rec").success
    with operation_factory() as db:
        assert orchestrate_task_query("推荐佛山2099-08-18的巡检窗口", user_id="owner", session_id="mixed-search", db=db, idempotency_key="standalone-rec").success
    context = session_memory_store.get("mixed-search", user_id="owner")
    assert not context.get("last_recommended_windows")
    with operation_factory() as db:
        selected = orchestrate_task_query("选择第一个窗口", user_id="owner", session_id="mixed-search", db=db, idempotency_key="must-not-select-old")
    assert not selected.success


def test_direct_search_deadline_has_an_explicit_retryable_http_status():
    from fastapi import HTTPException
    from main import _search_result
    from app.services.execution_budget import ExecutionTimeout
    def expired():
        raise ExecutionTimeout("REQUEST_DEADLINE_EXCEEDED", "deadline reached")
    with pytest.raises(HTTPException) as error:
        _search_result(expired)
    assert error.value.status_code == 504
    assert error.value.detail["error_code"] == "REQUEST_DEADLINE_EXCEEDED"
