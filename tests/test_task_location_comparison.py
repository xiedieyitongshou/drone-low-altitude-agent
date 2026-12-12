from datetime import datetime, timedelta
from unittest.mock import Mock
import pytest

from app.db.models import User, MissionTask
from app.schemas.assessment import HourlyAssessment, CruiseAssessmentAdvice, RiskDecision
from app.schemas.comparison import ComparedLocationResult, MultiLocationComparisonRequest
from app.schemas.mission_task import MissionTaskCreateRequest, MissionTaskCompareRequest, MissionTaskSelectWindowRequest, MissionTaskUpdateRequest
from app.schemas.recommendation import RecommendationSearchContinue
from app.services.mission_task_management import create_mission_task, update_mission_task
from app.services.mission_task_comparison import compare_mission_task_locations
from app.services.mission_task_execution import select_mission_task_window, _build_preflight_request
from app.services.mission_task_versioning import MissionTaskVersionConflictError
from app.services import recommendation_search as searches
from app.services.comparison import location_comparison as comparison
from app.services.task_orchestrator import orchestrate_task_query
from test_task_creation_idempotency import operation_factory, operation_client, headers  # noqa: F401
from test_recommendation_search import result


def row(location, decisions):
    hours = [HourlyAssessment(fx_time=(datetime(2099, 8, 18, 14) + timedelta(hours=i)).isoformat()+"+08:00", decision=d)
        for i, d in enumerate(decisions)]
    decision = RiskDecision.PROHIBITED if all(d == "禁飞" for d in decisions) else RiskDecision.SUITABLE
    return ComparedLocationResult(rank=0, location=location, location_id=location, overall_decision=decision,
        advice=CruiseAssessmentAdvice(allow_cruise=decision != RiskDecision.PROHIBITED, overall_decision=decision, hourly_assessment=hours))


def provider(monkeypatch, decisions=None, failed=()):
    calls = []
    def branch(location, payload):
        calls.append(location)
        if location in failed:
            return None, None, TimeoutError("weather timeout")
        return row(location, (decisions or {}).get(location, ["禁飞"]*4)), None, None
    monkeypatch.setattr(comparison, "_evaluate_location_branch", branch)
    return calls


def create(db, **kw):
    return create_mission_task(db=db, current_user=db.get(User, "owner"), payload=MissionTaskCreateRequest(
        title="演示", location="深圳", candidate_locations=["广州", "佛山"], date="2099-08-18",
        start_time="14:00", end_time="18:00", task_type="inspection", risk_policy="suitable_only", **kw))


def run(db, task, key="compare", **kw):
    return compare_mission_task_locations(db=db, current_user=db.get(User, "owner"), task_id=task.id,
        payload=MissionTaskCompareRequest(expected_version=task.version, **kw), operation_key=key)


@pytest.mark.parametrize("decisions,risk,min_hours,feasible", [
    (["禁飞"]*4, "non_prohibited", 1, False),
    (["慎飞"]*4, "suitable_only", 2, False),
    (["慎飞"]*4, "non_prohibited", 2, True),
    (["适飞", "禁飞", "适飞", "禁飞"], "suitable_only", 2, False),
    (["适飞"]*4, "suitable_only", 2, True),
])
def test_feasibility_before_ranking(monkeypatch, decisions, risk, min_hours, feasible):
    provider(monkeypatch, {"深圳": decisions})
    response = comparison.compare_locations(MultiLocationComparisonRequest(locations=["深圳", "广州"], date="2099-08-18",
        start_time="14:00", end_time="18:00", risk_policy=risk, min_window_hours=min_hours))
    assert bool(response.recommended_location) == feasible
    assert len(response.top_k_locations) == int(feasible)
    assert len(response.comparisons) == 2


@pytest.mark.parametrize("values", [{"date": "not-a-date"}, {"start_time": "99:00"}])
def test_invalid_comparison_range_is_rejected_before_weather(monkeypatch, values):
    from pydantic import ValidationError
    calls = provider(monkeypatch)
    with pytest.raises(ValidationError):
        comparison.compare_locations(MultiLocationComparisonRequest(**{
            "locations": ["深圳", "广州"], "date": "2099-08-18", "start_time": "14:00", "end_time": "18:00", **values}))
    assert not calls


def test_found_result_does_not_search_or_change_task_and_can_select(operation_factory, monkeypatch):
    calls = provider(monkeypatch, {"广州": ["适飞"]*4})
    alt = Mock(side_effect=AssertionError("must not search alternatives"))
    monkeypatch.setattr(searches, "build_recommendation_response", alt)
    with operation_factory() as db:
        task = create(db, min_window_hours=3)
        response = run(db, task)
        assert response.search["flow_status"] == "finished" and response.search["alternative_search_count"] == 0
        assert response.comparison["request"]["min_window_hours"] == 3
        assert set(calls) == {"深圳", "广州", "佛山"}
        assert db.get(MissionTask, task.id).location_text == "深圳"
        window = response.recommendation.recommended_windows[0]
        assert window.location == "广州" and window.duration_hours == 4
        selected = select_mission_task_window(db=db, current_user=db.get(User, "owner"), task_id=task.id,
            payload=MissionTaskSelectWindowRequest(expected_version=response.request["task_version"],
                search_id=response.search["search_id"], recommendation_id=window.recommendation_id, window_id=window.window_id))
        assert selected.status == "scheduled" and selected.location == "广州"
        assert _build_preflight_request(db.get(MissionTask, task.id)).location == "广州"
        assert alt.call_count == 0


def test_no_result_questions_then_only_one_new_batch(operation_factory, monkeypatch):
    calls = provider(monkeypatch)
    alt_calls = []
    def alt(payload, **kwargs):
        alt_calls.append(payload.location)
        assert kwargs["excluded_location_ids"] == {"深圳", "广州", "佛山"}
        assert payload.min_window_hours == 2 and payload.risk_policy == "suitable_only"
        return result(payload, True)
    monkeypatch.setattr(searches, "build_recommendation_response", alt)
    with operation_factory() as db:
        task = create(db)
        pending = run(db, task)
        assert pending.requires_clarification and pending.search["flow_status"] == "awaiting_permission"
        saved_version = pending.request["task_version"]
        replay = run(db, task)
        assert replay.search["search_id"] == pending.search["search_id"] and len(calls) == 3
        no_new = searches.continue_search(db=db, user_id="owner", task_id=task.id, search_id=pending.search["search_id"],
            payload=RecommendationSearchContinue(expected_version=saved_version, search_revision=pending.search["search_revision"],
                allow_location_change=True, candidate_locations=["广州", "佛山"]), operation_key="already-checked")
        assert no_new.search["flow_status"] == "awaiting_candidates" and not alt_calls
        finished = searches.continue_search(db=db, user_id="owner", task_id=task.id, search_id=pending.search["search_id"],
            payload=RecommendationSearchContinue(expected_version=no_new.request["task_version"], search_revision=no_new.search["search_revision"],
                candidate_locations=["中山"]), operation_key="new-location")
        assert finished.search["alternative_search_count"] == 1 and alt_calls == ["中山"]
        again = searches.continue_search(db=db, user_id="owner", task_id=task.id, search_id=pending.search["search_id"],
            payload=RecommendationSearchContinue(expected_version=finished.request["task_version"], search_revision=finished.search["search_revision"]), operation_key="continue-again")
        assert again.search["alternative_search_count"] == 1 and alt_calls == ["中山"]
        assert db.get(MissionTask, task.id).location_text == "深圳"


def test_partial_data_failure_is_not_no_feasible(operation_factory, monkeypatch):
    provider(monkeypatch, failed={"佛山"})
    with operation_factory() as db:
        task = create(db, allow_location_change=True)
        response = run(db, task, candidate_locations=["中山"])
        assert response.search["outcome"] == "partial_result" and not response.requires_clarification
        assert response.search["alternative_search_count"] == 0


def test_stale_task_during_comparison_cannot_publish(operation_factory, monkeypatch):
    provider(monkeypatch)
    original = comparison._evaluate_location_branch
    changed = []
    def branch(location, payload):
        if not changed:
            changed.append(True)
            with operation_factory() as other:
                current = other.get(MissionTask, task.id)
                update_mission_task(db=other, current_user=other.get(User, "owner"), task_id=task.id,
                    payload=MissionTaskUpdateRequest(expected_version=current.version, min_window_hours=3))
        return original(location, payload)
    # Make the mutation once before entering the threaded comparison itself.
    from app.services import mission_task_comparison
    compare = mission_task_comparison.compare_locations
    def mutate(payload):
        branch("深圳", payload)
        return compare(payload)
    monkeypatch.setattr(mission_task_comparison, "compare_locations", mutate)
    with operation_factory() as db:
        task = create(db)
        with pytest.raises(MissionTaskVersionConflictError):
            run(db, task)


@pytest.mark.parametrize("runtime", ["loop", "legacy"])
def test_agent_comparison_uses_task_then_shared_alternative_tool(operation_factory, monkeypatch, runtime):
    monkeypatch.setenv("AGENT_RUNTIME_MODE", runtime)
    calls = provider(monkeypatch)
    monkeypatch.setattr(searches, "build_recommendation_response", lambda payload, **kw: result(payload, True))
    with operation_factory() as db:
        created = orchestrate_task_query("创建一个深圳2099年8月18日14:00到18:00的巡检任务，候选地点有广州和佛山", user_id="owner", session_id="compare-agent", db=db)
        assert created.success
        pending = orchestrate_task_query("比选这个任务的候选地点", user_id="owner", session_id="compare-agent", db=db)
        assert pending.agent_runtime["status"] == "needs_clarification", pending.model_dump()
        finished = orchestrate_task_query("可以，试试中山", user_id="owner", session_id="compare-agent", db=db)
        assert finished.success, finished.model_dump()
        payload = finished.result.get("final_business_result") or finished.result
        assert payload["search"]["alternative_search_count"] == 1 and len(calls) == 3
        chosen = orchestrate_task_query("选择第一个窗口", user_id="owner", session_id="compare-agent", db=db)
        assert chosen.success, chosen.model_dump()
        assert db.get(MissionTask, payload["search"]["task_id"]).location_text == "中山"


def test_forbidden_location_change_and_all_data_failures(operation_factory, monkeypatch):
    calls = provider(monkeypatch, failed={"深圳", "广州", "佛山"})
    with operation_factory() as db:
        fixed = create(db, allow_location_change=False)
        with pytest.raises(ValueError, match="不允许换地点"):
            run(db, fixed)
        assert not calls
        task = create(db)
        response = run(db, task)
        assert response.search["outcome"] == "data_unavailable" and not response.requires_clarification
        assert response.search["alternative_search_count"] == 0


@pytest.mark.parametrize("override", [{"min_window_hours": 1}, {"risk_policy": "non_prohibited"}])
def test_comparison_cannot_silently_relax_saved_task_constraints(operation_factory, monkeypatch, override):
    calls = provider(monkeypatch)
    with operation_factory() as db:
        task = create(db, min_window_hours=2)
        with pytest.raises(ValueError, match="任务"):
            run(db, task, **override)
        assert not calls


@pytest.mark.parametrize("intent,expected", [("compare_task", "/tasks/{task_id}/compare"), ("recommend", "/cruise/recommend")])
def test_completed_search_continuation_keeps_its_business_route(intent, expected):
    from app.services.recommendation_language import parse_search_followup
    parsed = parse_search_followup("继续", {"search_id": "search", "intent": intent, "current_task_id": "task"})
    assert parsed.target_endpoint == expected
    assert parsed.parsed.get("task_id") == ("task" if intent == "compare_task" else None)


def test_http_requires_identity_and_persists_constraints(operation_client, monkeypatch):
    provider(monkeypatch, {"广州": ["适飞"]*4})
    task = operation_client.post("/tasks", json={"title":"比选", "location":"深圳", "candidate_locations":["广州"],
        "date":"2099-08-18", "start_time":"14:00", "end_time":"18:00", "min_window_hours":3, "task_type":"inspection"}, headers=headers()).json()
    url = f"/tasks/{task['id']}/compare"
    assert operation_client.post(url, json={"expected_version": task["version"]}, headers={k:v for k,v in headers().items() if k != "Idempotency-Key"}).status_code == 428
    response = operation_client.post(url, json={"expected_version": task["version"]}, headers={**headers(), "Idempotency-Key":"compare-http"})
    assert response.status_code == 200, response.text
    assert response.json()["comparison"]["request"]["min_window_hours"] == 3
