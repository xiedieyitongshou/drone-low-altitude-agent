"""Task comparison reuses the same durable search and window-selection contract."""
from app.schemas.comparison import MultiLocationComparisonRequest
from app.schemas.mission_task import MissionTaskCompareRequest
from app.schemas.recommendation import RecommendationSearchRequest, RecommendationResponse, RecommendationResult, RecommendationStrategy
from app.schemas.request import CruiseEvaluateRequest
from app.services.comparison import compare_locations
from app.services.mission_task_execution import _get_owned_active_task, _ensure_task_fields, task_window_constraints
from app.services.recommendation_search import start_search


def compare_mission_task_locations(*, db, current_user, task_id, payload: MissionTaskCompareRequest,
                                   operation_key, auto_continue=True):
    task = _get_owned_active_task(db=db, current_user=current_user, task_id=task_id)
    _ensure_task_fields(task, required_fields=["location_text", "task_date", "start_time", "end_time", "task_type"])
    preferences = (task.metadata_json or {}).get("recommendation_preferences", {})
    if preferences.get("allow_location_change") is False:
        raise ValueError("任务当前不允许换地点，请先修改任务设置再比选。")
    locations = list(dict.fromkeys(str(value).strip() for value in (
        payload.locations or [task.location_text, *(task.candidate_locations_json or [])]) if str(value).strip()))
    if not 2 <= len(locations) <= 4:
        raise ValueError("任务比选需要 2 至 4 个不同地点，请先设置任务地点及候选地点。")
    minimum, policy = task_window_constraints(task, payload.min_window_hours, payload.risk_policy)
    request = MultiLocationComparisonRequest(locations=locations, date=task.task_date,
        start_time=task.start_time, end_time=task.end_time, task_type=task.task_type, purpose=task.purpose,
        comparison_mode=payload.comparison_mode, min_window_hours=minimum, risk_policy=policy)
    permission = payload.allow_location_change if "allow_location_change" in payload.model_fields_set else preferences.get("allow_location_change")
    search_request = RecommendationSearchRequest(location=locations[0], date=request.date,
        start_time=request.start_time, end_time=request.end_time, task_type=request.task_type, purpose=request.purpose,
        min_window_hours=request.min_window_hours, risk_policy=request.risk_policy,
        allow_location_change=permission, candidate_locations=payload.candidate_locations)

    def primary(_):
        result = compare_locations(request)
        windows = [window.model_copy(deep=True) for item in result.comparisons if item.feasible for window in item.feasible_windows]
        for rank, window in enumerate(windows[:5], 1):
            window.rank = rank
        bounds = CruiseEvaluateRequest(location=locations[0], date=request.date,
            start_time=request.start_time, end_time=request.end_time, task_type=request.task_type)
        return RecommendationResponse(request={**request.model_dump(mode="json"),
            "location": locations[0], "range_start": bounds.start_datetime, "range_end": bounds.end_datetime,
            "checked_location_ids": [item.location_id for item in result.comparisons if item.location_id],
            "comparison_incomplete": any(not item.available for item in result.comparisons),
            "comparison_all_unavailable": all(not item.available for item in result.comparisons)},
            recommendation=RecommendationResult(strategy=RecommendationStrategy(min_window_hours=request.min_window_hours),
                recommended_windows=windows[:5], total_candidates=len(windows)), comparison=result.model_dump(mode="json"))

    return start_search(db=db, user_id=current_user.id, task_id=task_id, expected_version=payload.expected_version,
        payload=search_request, operation_key=operation_key, auto_continue=auto_continue,
        primary_recommender=primary, primary_locations=locations)
