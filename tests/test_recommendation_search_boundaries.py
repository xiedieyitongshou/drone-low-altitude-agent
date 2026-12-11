from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest

from app.schemas.assessment import HourlyAssessment, RiskDecision
from app.schemas.weather import LocationInfo, WeatherDataBundle, WeatherHourData
from app.schemas.warning import WarningDataBundle
from app.schemas.recommendation import RecommendationSearchContinue
from app.services import recommendation_search as searches
from app.services.recommendation.hourly_scan import build_recommendation_from_weather
from app.services.recommendation.window_recommender import RecommendationConfig, build_recommendation_result
from app.services.weather.exceptions import WeatherDataError
from test_task_creation_idempotency import operation_factory  # noqa: F401
from test_recommendation_search import factory, request, result, start  # noqa: F401


def weather(times):
    return WeatherDataBundle(location=LocationInfo(location_id="A", name="深圳", latitude="22", longitude="113"),
        hourly_weather=[WeatherHourData(fx_time=time, text="晴", wind_scale="1", wind_speed="3", precip="0", pop="0", humidity="50") for time in times])


def test_explicit_range_clips_partial_hours_and_rejects_missing_coverage():
    hours = [f"2099-08-18T{h}:00:00+08:00" for h in range(13, 20)]
    values = dict(location="深圳", date_text="2099-08-18", task_type="inspection",
        warnings=WarningDataBundle(warnings=[]), range_start="2099-08-18T14:30:00+08:00", range_end="2099-08-18T17:30:00+08:00")
    filtered, _, recommendation = build_recommendation_from_weather(weather_data=weather(hours), **values)
    assert [h.fx_time for h in filtered] == [hours[2], hours[3]]
    assert recommendation.recommended_windows[0].start_time == "2099-08-18T15:00:00+08:00"
    assert recommendation.recommended_windows[0].end_time == "2099-08-18T17:00:00+08:00"
    with pytest.raises(WeatherDataError):
        build_recommendation_from_weather(weather_data=weather([h for h in hours if "T16:" not in h]), **values)


def test_suitable_only_splits_caution_hours_instead_of_downgrading_policy():
    hours = [HourlyAssessment(fx_time=f"2099-08-18T{h}:00:00+08:00", decision=RiskDecision.CAUTION if h == 15 else RiskDecision.SUITABLE) for h in range(14, 18)]
    permissive = build_recommendation_result(hours, RecommendationConfig(min_window_hours=2))
    strict = build_recommendation_result(hours, RecommendationConfig(min_window_hours=2, suitable_only=True))
    assert permissive.recommended_windows[0].duration_hours == 4
    assert strict.recommended_windows[0].duration_hours == 2
    assert strict.recommended_windows[0].start_time == "2099-08-18T16:00:00+08:00"


def test_midnight_range_has_correct_full_datetimes():
    hours = ["2099-08-18T23:00:00+08:00", "2099-08-19T00:00:00+08:00", "2099-08-19T01:00:00+08:00"]
    _, _, recommendation = build_recommendation_from_weather(location="深圳", date_text="2099-08-18", task_type="cruise",
        weather_data=weather(hours), warnings=WarningDataBundle(warnings=[]), range_start=hours[0], range_end="2099-08-19T02:00:00+08:00")
    assert recommendation.recommended_windows[0].duration_hours == 3
    assert recommendation.recommended_windows[0].end_time == "2099-08-19T02:00:00+08:00"


def test_two_concurrent_continuations_create_one_batch(operation_factory, monkeypatch):
    entered, release = Event(), Event()
    calls = []
    def provider(payload, **kw):
        calls.append(payload.location)
        if payload.location == "广州":
            entered.set()
            assert release.wait(10)
        return result(payload, payload.location == "广州")
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with operation_factory() as db:
        pending = searches.start_search(db=db, user_id="owner", payload=request(), operation_key="concurrent-start")
    continuation = RecommendationSearchContinue(search_revision=pending.search["search_revision"], allow_location_change=True, candidate_locations=["广州"])
    def run(key):
        with operation_factory() as db:
            return searches.continue_search(db=db, user_id="owner", search_id=pending.search["search_id"], payload=continuation, operation_key=key)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(run, "first")
        try:
            assert entered.wait(10)
            with pytest.raises(searches.RecommendationSearchError, match="正在执行"):
                run("second")
        finally:
            release.set()
        completed = first.result(timeout=10)
    assert completed.search["alternative_search_count"] == 1
    assert calls == ["深圳", "广州"]


def test_crash_after_committed_claim_keeps_attempt_consumed(factory, monkeypatch):
    calls = []
    def provider(payload, **kw):
        calls.append(payload.location)
        if payload.location == "广州":
            raise SystemExit("simulated process termination")
        return result(payload)
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with factory() as db:
        pending = start(db)
        continuation = RecommendationSearchContinue(search_revision=pending.search["search_revision"], allow_location_change=True, candidate_locations=["广州"])
        with pytest.raises(SystemExit):
            searches.continue_search(db=db, user_id="search-owner", search_id=pending.search["search_id"], payload=continuation, operation_key="crash")
    monkeypatch.setattr(searches, "_now", lambda: datetime.now(timezone.utc) + timedelta(seconds=60))
    with factory() as db:
        recovered = searches.continue_search(db=db, user_id="search-owner", search_id=pending.search["search_id"], payload=continuation, operation_key="crash")
    assert recovered.search["alternative_search_count"] == 1
    assert recovered.search["outcome"] == "data_unavailable"
    assert calls == ["深圳", "广州"]


def test_ambiguous_candidate_is_not_silently_resolved_to_first_match(monkeypatch):
    from unittest.mock import Mock
    from app.services import recommendation_executor as executor
    from app.schemas.recommendation import RecommendationRequest
    provider = Mock()
    provider.lookup_location.return_value = [LocationInfo(location_id=value, name="同名地点", latitude="22", longitude="113") for value in ("B", "C")]
    monkeypatch.setattr(executor, "QWeatherService", lambda: provider)
    with pytest.raises(WeatherDataError, match="歧义"):
        executor.build_recommendation_response(RecommendationRequest(location="同名地点", date="2099-08-18"), strict_location=True)
    provider.get_hourly_weather.assert_not_called()


def test_same_location_id_is_skipped_before_weather_query(monkeypatch):
    from unittest.mock import Mock
    from app.services import recommendation_executor as executor
    from app.services.recommendation_executor import DuplicateRecommendationLocation
    from app.schemas.recommendation import RecommendationRequest
    provider = Mock()
    provider.lookup_location.return_value = [LocationInfo(location_id="A", name="别名", latitude="22", longitude="113")]
    monkeypatch.setattr(executor, "QWeatherService", lambda: provider)
    with pytest.raises(DuplicateRecommendationLocation):
        executor.build_recommendation_response(RecommendationRequest(location="别名", date="2099-08-18"), excluded_location_ids={"A"}, strict_location=True)
    provider.get_hourly_weather.assert_not_called()


def test_all_candidates_unavailable_is_not_reported_as_infeasible(factory, monkeypatch):
    def provider(payload, **kwargs):
        if payload.location != "深圳":
            raise TimeoutError("unavailable")
        return result(payload)
    monkeypatch.setattr(searches, "build_recommendation_response", provider)
    with factory() as db:
        response = start(db, request(allow_location_change=True, candidate_locations=["广州", "佛山"]))
    assert response.search["outcome"] == "data_unavailable"
    assert "未能完成判断" in response.message
