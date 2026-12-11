from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.db.models import User, MissionTask
from app.schemas.recommendation import (RecommendationRequest, RecommendationResponse, RecommendationResult,
    RecommendationStrategy, RecommendationWindow, RecommendationSearchRequest, RecommendationSearchContinue)
from app.schemas.mission_task import MissionTaskCreateRequest, MissionTaskRecommendRequest, MissionTaskSelectWindowRequest, MissionTaskUpdateRequest
from app.services import recommendation_search as searches
from app.services.mission_task_management import create_mission_task, update_mission_task
from app.services.mission_task_execution import recommend_mission_task_windows, select_mission_task_window, _build_preflight_request
from app.services.mission_task_versioning import MissionTaskVersionConflictError


@pytest.fixture
def factory(api_session_factory):
    with api_session_factory() as db:
        db.add_all([User(id="search-owner", username="search-owner", password_hash="unused", role="user", is_active=True),
                    User(id="search-other", username="search-other", password_hash="unused", role="user", is_active=True)])
        db.commit()
    return api_session_factory


def request(**values):
    return RecommendationSearchRequest(location="深圳", date="2099-08-18", start_time="14:00", end_time="18:00", task_type="inspection", **values)


def result(payload, found=False):
    windows = [RecommendationWindow(rank=1, start_time="2099-08-18T15:00:00+08:00", end_time="2099-08-18T17:00:00+08:00",
        duration_hours=2, overall_decision="适飞", risk_score=0)] if found else []
    return RecommendationResponse(request={**payload.model_dump(), "range_start": "2099-08-18T14:00:00+08:00", "range_end": "2099-08-18T18:00:00+08:00"},
        recommendation=RecommendationResult(strategy=RecommendationStrategy(min_window_hours=payload.min_window_hours), recommended_windows=windows,
            total_candidates=len(windows)))


def start(db, payload=None, key="start"):
    return searches.start_search(db=db, user_id="search-owner", payload=payload or request(), operation_key=key)


def resume(db, response, key="continue", **values):
    return searches.continue_search(db=db, user_id="search-owner", search_id=response.search["search_id"],
        payload=RecommendationSearchContinue(search_revision=response.search["search_revision"], **values), operation_key=key)


@pytest.mark.parametrize("permission,found,status", [(None, True, "finished"), (False, False, "finished"),
    (None, False, "awaiting_permission"), (True, False, "awaiting_candidates")])
def test_primary_decision_never_calls_alternatives(factory, monkeypatch, permission, found, status):
    provider = Mock(side_effect=lambda payload: result(payload, found))
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with factory() as db:
        response = start(db, request(allow_location_change=permission))
    assert provider.call_count == 1
    assert response.search["flow_status"] == status
    assert response.search["alternative_search_count"] == 0


def test_followup_then_retry_and_new_key_cannot_run_second_batch(factory, monkeypatch):
    calls = []
    def provider(payload, **kwargs):
        calls.append((payload, kwargs))
        response = result(payload, payload.location == "广州")
        if payload.location == "深圳":
            response.empty_reason = "原地点风险阻断"
        return response
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with factory() as db:
        pending = start(db, request(candidate_locations=["广州"]))
        assert len(calls) == 1
        finished = resume(db, pending, allow_location_change=True)
        replay = resume(db, pending, allow_location_change=True)
        again = resume(db, finished, key="other")
        assert finished.model_dump() == replay.model_dump()
        assert again.search["alternative_search_count"] == 1
        assert finished.recommendation.recommended_windows[0].location == "广州"
        assert finished.weather is None
        assert finished.empty_reason is None
    assert len(calls) == 2
    assert calls[1][0].start_time == "14:00"
    assert calls[1][1]["fixed_range"] == ("2099-08-18T14:00:00+08:00", "2099-08-18T18:00:00+08:00")


def test_authorized_batch_deduplicates_text_and_preserves_risk(factory, monkeypatch):
    calls = []
    def provider(payload, **kwargs):
        calls.append(payload)
        return result(payload, payload.location != "深圳")
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with factory() as db:
        response = start(db, request(allow_location_change=True, candidate_locations=["深圳", "广州", "广州"], risk_policy="suitable_only"))
    assert [p.location for p in calls] == ["深圳", "广州"]
    assert calls[-1].risk_policy == "suitable_only"
    assert response.search["alternative_search_count"] == 1


@pytest.mark.parametrize("found", [True, False])
def test_partial_failure_never_claims_all_locations_impossible(factory, monkeypatch, found):
    def provider(payload, **kwargs):
        if payload.location == "佛山":
            raise TimeoutError("weather timeout")
        return result(payload, found and payload.location == "广州")
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with factory() as db:
        response = start(db, request(allow_location_change=True, candidate_locations=["广州", "佛山"]))
    assert response.search["outcome"] == "partial_result"
    assert "不完整" in response.message
    assert bool(response.recommendation.recommended_windows) == found


def test_primary_data_failure_is_not_an_empty_result(factory, monkeypatch):
    provider = Mock(side_effect=RuntimeError("forecast unavailable"))
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with factory() as db:
        response = start(db, request(allow_location_change=True, candidate_locations=["广州"]))
    assert response.search["outcome"] == "data_unavailable"
    assert response.search["alternative_search_count"] == 0
    assert provider.call_count == 1


def test_expiry_owner_and_mismatched_idempotency(factory, monkeypatch):
    monkeypatch.setattr(searches, "build_recommendation_response", lambda payload: result(payload))
    with factory() as db:
        response = start(db)
        with pytest.raises(searches.RecommendationSearchError):
            searches.get_search(db=db, user_id="search-other", search_id=response.search["search_id"])
        from app.services.idempotency import IdempotencyError
        with pytest.raises(IdempotencyError):
            start(db, request(allow_location_change=False))
        db.rollback()
        store = searches.SearchStore(db, "search-owner")
        state = store.get(response.search["search_id"])
        state["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        store.save(state)
        with pytest.raises(searches.RecommendationSearchError, match="过期"):
            searches.get_search(db=db, user_id="search-owner", search_id=response.search["search_id"])


def test_interrupted_claim_is_never_redispatched(factory, monkeypatch):
    provider = Mock(side_effect=lambda payload: result(payload))
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with factory() as db:
        pending = start(db)
        store = searches.SearchStore(db, "search-owner")
        state = store.get(pending.search["search_id"])
        state.update(flow_status="alternative_running", alternative_search_count=1,
                     stage_deadline=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
        store.save(state)
        response = resume(db, pending, allow_location_change=True, candidate_locations=["广州"])
    assert response.search["outcome"] == "data_unavailable"
    assert provider.call_count == 1


def task(db):
    return create_mission_task(db=db, current_user=db.get(User, "search-owner"), payload=MissionTaskCreateRequest(
        title="Search task", location="深圳", date="2099-08-18", start_time="14:00", end_time="18:00", task_type="inspection",
        allow_location_change=True, candidate_locations=["广州"]))


def test_task_select_atomically_applies_location_and_preflight_time(factory, monkeypatch):
    monkeypatch.setattr(searches, "build_recommendation_response", lambda payload, **kw: result(payload, payload.location == "广州"))
    with factory() as db:
        created = task(db)
        response = recommend_mission_task_windows(db=db, current_user=db.get(User, "search-owner"), task_id=created.id,
            payload=MissionTaskRecommendRequest(expected_version=created.version, search_enabled=True), operation_key="task-start")
        assert db.get(MissionTask, created.id).location_text == "深圳"
        window = response.recommendation.recommended_windows[0]
        payload = MissionTaskSelectWindowRequest(expected_version=response.request["task_version"], search_id=response.search["search_id"],
            window_id=window.window_id, recommendation_id=window.recommendation_id)
        selected = select_mission_task_window(db=db, current_user=db.get(User, "search-owner"), task_id=created.id, payload=payload, operation_key="select")
        assert selected.location == "广州" and selected.selected_window["location"] == "广州"
        assert selected.start_time == "14:00" and selected.status == "scheduled"
        preflight = _build_preflight_request(db.get(MissionTask, created.id))
        assert (preflight.location, preflight.start_time, preflight.end_time) == ("广州", "15:00", "17:00")
        replay = select_mission_task_window(db=db, current_user=db.get(User, "search-owner"), task_id=created.id, payload=payload, operation_key="select")
        assert replay.version == selected.version


def test_new_batch_rejects_rank_only_and_arbitrary_window(factory, monkeypatch):
    monkeypatch.setattr(searches, "build_recommendation_response", lambda payload, **kw: result(payload, True))
    with factory() as db:
        created = task(db)
        response = recommend_mission_task_windows(db=db, current_user=db.get(User, "search-owner"), task_id=created.id,
            payload=MissionTaskRecommendRequest(expected_version=created.version, search_enabled=True))
        with pytest.raises(ValueError, match="批次"):
            select_mission_task_window(db=db, current_user=db.get(User, "search-owner"), task_id=created.id,
                payload=MissionTaskSelectWindowRequest(expected_version=response.request["task_version"], rank=1))


def test_task_change_during_weather_rejects_late_publication(factory, monkeypatch):
    def provider(payload, **kwargs):
        with factory() as other:
            current = other.query(MissionTask).one()
            update_mission_task(db=other, current_user=other.get(User, "search-owner"), task_id=current.id,
                payload=MissionTaskUpdateRequest(expected_version=current.version, location="佛山"))
        return result(payload, True)
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with factory() as db:
        created = task(db)
        with pytest.raises(MissionTaskVersionConflictError):
            recommend_mission_task_windows(db=db, current_user=db.get(User, "search-owner"), task_id=created.id,
                payload=MissionTaskRecommendRequest(expected_version=created.version, search_enabled=True))
    with factory() as db:
        current = db.get(MissionTask, created.id)
        assert current.location_text == "佛山" and current.selected_window_json is None


def test_user_metadata_cannot_forge_recommendation_permissions_or_search_count(factory):
    with factory() as db:
        created = task(db)
        changed = update_mission_task(db=db, current_user=db.get(User, "search-owner"), task_id=created.id,
            payload=MissionTaskUpdateRequest(expected_version=created.version, metadata={
                "recommendation_search": {"alternative_search_count": 0},
                "recommendation_preferences": {"allow_location_change": False, "risk_policy": "unsafe"}}))
        current = db.get(MissionTask, created.id)
        assert current.metadata_json["recommendation_preferences"]["allow_location_change"] is True
        assert "recommendation_search" not in current.metadata_json
        reset = update_mission_task(db=db, current_user=db.get(User, "search-owner"), task_id=changed.id,
            payload=MissionTaskUpdateRequest(expected_version=changed.version, risk_policy=None))
        assert reset.risk_policy == "non_prohibited"


@pytest.mark.parametrize("values", [{"start_time": "14:00"}, {"start_time": "14:30", "end_time": "16:00"}, {"scan_hours": 0}])
def test_invalid_time_constraints_are_rejected(values):
    with pytest.raises(ValidationError):
        RecommendationRequest(location="深圳", date="2099-08-18", **values)
