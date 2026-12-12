from typing import Any, Literal
from pydantic import BaseModel, Field, field_validator, model_validator

from app.rules.mission_profiles import is_supported_task_type, normalize_task_type
from app.schemas.assessment import HourlyAssessment, RiskDecision
from app.schemas.warning import WarningDataBundle
from app.schemas.weather import WeatherDataBundle


class RecommendationWindow(BaseModel):
    window_id: str | None = None
    recommendation_id: str | None = None
    location: str | None = None
    location_id: str | None = None
    source_stage: str | None = None
    rank: int
    start_time: str
    end_time: str
    duration_hours: int
    overall_decision: RiskDecision
    risk_score: int = Field(..., description="风险分数，越低越优")
    reasons: list[str] = Field(default_factory=list)
    hourly_assessment: list[HourlyAssessment] = Field(default_factory=list)


class RecommendationStrategy(BaseModel):
    min_window_hours: int
    sort_rules: list[str] = Field(default_factory=list)


class RecommendationResult(BaseModel):
    strategy: RecommendationStrategy
    recommended_windows: list[RecommendationWindow] = Field(default_factory=list)
    total_candidates: int = 0


class RecommendationRequest(BaseModel):
    location: str
    date: str
    task_type: str = "cruise"
    purpose: str | None = None
    scan_hours: int = Field(default=72, ge=1, le=168)
    min_window_hours: int = Field(default=2, ge=1, le=24)
    start_time: str | None = None
    end_time: str | None = None
    risk_policy: Literal["non_prohibited", "suitable_only"] = "non_prohibited"

    @model_validator(mode="after")
    def validate_range(self):
        from datetime import datetime, timedelta
        from app.schemas.request import CruiseEvaluateRequest
        if bool(self.start_time) != bool(self.end_time):
            raise ValueError("start_time and end_time must be provided together")
        normalized = CruiseEvaluateRequest(location=self.location, date=self.date, start_time=self.start_time or "00:00",
            end_time=self.end_time or "24:00", task_type=self.task_type)
        if self.start_time:
            start, end = datetime.fromisoformat(normalized.start_datetime), datetime.fromisoformat(normalized.end_datetime)
            aligned = start.replace(minute=0, second=0, microsecond=0)
            if aligned < start:
                aligned += timedelta(hours=1)
            if (end.replace(minute=0, second=0, microsecond=0) - aligned).total_seconds() < self.min_window_hours * 3600:
                raise ValueError("所选时段在整小时粒度下不足以覆盖所需连续窗口")
        return self

    @field_validator("task_type")
    @classmethod
    def validate_task_type(cls, value: str) -> str:
        normalized = normalize_task_type(value)
        if not is_supported_task_type(normalized):
            raise ValueError("task_type must be one of: cruise, inspection, hover, survey")
        return normalized


class RecommendationResponse(BaseModel):
    comparison: dict[str, Any] | None = None
    request: dict[str, Any]
    weather: WeatherDataBundle | None = None
    warnings: WarningDataBundle | None = None
    recommendation: RecommendationResult
    search: dict[str, Any] | None = None
    primary_result: dict[str, Any] | None = None
    location_results: list[dict[str, Any]] = Field(default_factory=list)
    message: str = ""
    requires_clarification: bool = False
    empty_reason: str | None = None


class RecommendationSearchRequest(RecommendationRequest):
    allow_location_change: bool | None = None
    candidate_locations: list[str] = Field(default_factory=list, max_length=3)


class RecommendationSearchContinue(BaseModel):
    search_revision: int = Field(ge=1)
    expected_version: int | None = Field(default=None, ge=1)
    allow_location_change: bool | None = None
    candidate_locations: list[str] | None = Field(default=None, max_length=3)
