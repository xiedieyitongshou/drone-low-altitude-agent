from typing import Literal
from pydantic import BaseModel, Field, field_validator, model_validator

from app.rules.mission_profiles import is_supported_task_type, normalize_task_type
from app.schemas.assessment import CruiseAssessmentAdvice, RiskDecision
from app.schemas.recommendation import RecommendationWindow
from app.schemas.warning import WarningDataBundle
from app.schemas.weather import LocationInfo


class MultiLocationComparisonRequest(BaseModel):
    locations: list[str] = Field(..., min_length=2, description="候选地点列表，至少 2 个")
    date: str
    start_time: str
    end_time: str
    task_type: str = "cruise"
    purpose: str | None = None
    top_k: int = 3
    comparison_mode: str = "default"
    min_window_hours: int = Field(default=1, ge=1, le=24)
    risk_policy: Literal["non_prohibited", "suitable_only"] = "non_prohibited"

    @model_validator(mode="after")
    def validate_range(self):
        from app.schemas.request import CruiseEvaluateRequest
        CruiseEvaluateRequest(location=self.locations[0], date=self.date, start_time=self.start_time,
            end_time=self.end_time, task_type=self.task_type)
        return self

    @field_validator("task_type")
    @classmethod
    def validate_task_type(cls, value: str) -> str:
        normalized = normalize_task_type(value)
        if not is_supported_task_type(normalized):
            raise ValueError("task_type must be one of: cruise, inspection, hover, survey")
        return normalized


class ComparedLocationResult(BaseModel):
    rank: int
    location: str
    available: bool = True
    location_id: str | None = None
    # Preserve the branch's retrieval context without expanding the public result.
    location_info: LocationInfo | None = Field(default=None, exclude=True)
    warnings: WarningDataBundle | None = Field(default=None, exclude=True)
    overall_decision: RiskDecision | None = None
    allow_cruise: bool | None = None
    risk_score: int | None = None
    score: float | None = None
    flyable_hour_count: int = 0
    max_continuous_flyable_hours: int = 0
    earliest_flyable_time: str | None = None
    window_quality_score: float | None = None
    best_window: RecommendationWindow | None = None
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    summary_risk_factors: list[str] = Field(default_factory=list)
    error_message: str | None = None
    advice: CruiseAssessmentAdvice | None = None
    feasible: bool = False
    feasible_windows: list[RecommendationWindow] = Field(default_factory=list)


class MultiLocationComparisonResponse(BaseModel):
    request: dict[str, object]
    comparisons: list[ComparedLocationResult] = Field(default_factory=list)
    top_k_locations: list[ComparedLocationResult] = Field(default_factory=list)
    recommended_location: ComparedLocationResult | None = None
