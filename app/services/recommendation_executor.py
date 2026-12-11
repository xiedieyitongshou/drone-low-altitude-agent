from contextlib import suppress
from datetime import timedelta

from app.schemas import RecommendationRequest, RecommendationResponse
from app.services.recommendation import build_recommendation_from_weather, build_recommendation_request_preview
from app.services.weather import QWeatherService, to_warning_data_bundle, to_weather_data_bundle


class DuplicateRecommendationLocation(ValueError):
    pass


def build_recommendation_response(payload: RecommendationRequest, *, fixed_range: tuple[str, str] | None = None,
                                  excluded_location_ids: set[str] | None = None, strict_location: bool = False) -> RecommendationResponse:
    weather_service = QWeatherService()
    try:
        locations = weather_service.lookup_location(payload.location, number=3 if strict_location else 1)
        if strict_location and len(locations) > 1:
            exact = [item for item in locations if item.name.strip().casefold() == payload.location.strip().casefold()]
            if len(exact) != 1:
                from app.services.weather.exceptions import WeatherDataError
                raise WeatherDataError("候选地点存在歧义，请补充城市或区域后重新推荐。", error_code="LOCATION_AMBIGUOUS", retryable=False)
            locations = exact
        selected_location = locations[0]
        if excluded_location_ids and selected_location.location_id in excluded_location_ids:
            raise DuplicateRecommendationLocation("候选与已检查地点相同，已跳过重复查询")
        if payload.start_time:
            from app.schemas.request import CruiseEvaluateRequest
            normalized = CruiseEvaluateRequest(location=payload.location, date=payload.date,
                start_time=payload.start_time, end_time=payload.end_time, task_type=payload.task_type)
            fixed_range = fixed_range or (normalized.start_datetime, normalized.end_datetime)
        hourly_response = weather_service.get_hourly_weather(selected_location.location_id, hours="72h")
        warning_response = weather_service.get_weather_warning(
            latitude=selected_location.latitude,
            longitude=selected_location.longitude,
        )

        standardized_weather = to_weather_data_bundle(selected_location, hourly_response)
        standardized_warnings = to_warning_data_bundle(warning_response)
        filtered_weather, advice, recommendation = build_recommendation_from_weather(
            location=payload.location,
            date_text=payload.date,
            task_type=payload.task_type,
            weather_data=standardized_weather,
            warnings=standardized_warnings,
            scan_hours=payload.scan_hours,
            min_window_hours=payload.min_window_hours,
            range_start=fixed_range[0] if fixed_range else None,
            range_end=fixed_range[1] if fixed_range else None,
            risk_policy=payload.risk_policy,
        )
        target_weather_bundle = standardized_weather.model_copy(update={"hourly_weather": filtered_weather})

        result = RecommendationResponse(
            request=build_recommendation_request_preview(
                location=payload.location,
                date_text=payload.date,
                task_type=payload.task_type,
                purpose=payload.purpose,
                scan_hours=payload.scan_hours,
                min_window_hours=payload.min_window_hours,
            ),
            weather=target_weather_bundle,
            warnings=standardized_warnings,
            recommendation=recommendation,
        )
        from app.services.weather.validation import weather_datetime
        result.request.update(start_time=payload.start_time, end_time=payload.end_time, risk_policy=payload.risk_policy)
        if not recommendation.recommended_windows:
            from app.schemas.assessment import RiskDecision
            if all(hour.decision == RiskDecision.PROHIBITED for hour in advice.hourly_assessment):
                result.empty_reason = "本次评估范围内的小时均被风险规则阻断。"
            elif payload.risk_policy == "suitable_only" and any(hour.decision == RiskDecision.CAUTION for hour in advice.hourly_assessment):
                result.empty_reason = "按只接受适飞的要求筛选后，连续时长不足。"
            else:
                result.empty_reason = "可用小时未形成满足最短时长要求的连续窗口。"
        if filtered_weather:
            result.request.update(range_start=weather_datetime(filtered_weather[0].fx_time).isoformat(),
                range_end=(weather_datetime(filtered_weather[-1].fx_time) + timedelta(hours=1)).isoformat())
        return result
    finally:
        with suppress(Exception):
            weather_service.close()
