"""Strict shared LangSmith external-experiment wire fields, with no runtime data capture."""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator


# Explicit wire schema. Local reports also contain knowledge IDs, messages and
# nested retrieval metadata. None of those objects may be serialized directly.
class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)


class Score(WireModel):
    key: str
    score: float = Field(ge=0, le=1)

    @field_validator("score")
    @classmethod
    def wire_precision(cls, value: float) -> float:
        # The external experiment endpoint rejects more than four decimals.
        # Round after range validation and leave the local reports untouched.
        return round(value, 4)


class RowMetadata(WireModel):
    latency_ms: float = Field(ge=0)


class TimedResult(WireModel):
    row_id: str
    evaluation_scores: list[Score]
    start_time: str
    end_time: str
    run_metadata: RowMetadata


class Revision(WireModel):
    batch_id: str
    git_sha: str | None = Field(pattern=r"^[0-9a-f]{40}$")
    git_dirty: bool | None
    suite_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    evaluator_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ExperimentBase(WireModel):
    experiment_name: str
    dataset_name: str
    experiment_start_time: str
    experiment_end_time: str
    summary_experiment_scores: list[Score]


def utc(value: str) -> datetime:
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid timestamp in report") from None
    if instant.utcoffset() != timedelta(0):
        raise ValueError("Expected a UTC timestamp")
    return instant


def scores(values: dict, metrics: tuple[str, ...]) -> list[Score]:
    result = []
    for key in metrics:
        value = values[key]
        if value is not None:
            result.append(Score(key=key, score=int(value) if isinstance(value, bool) else value))
    return result


def revision(meta: dict) -> dict:
    return dict(batch_id=str(UUID(meta["batch_id"])), git_sha=meta["git_sha"], git_dirty=meta["git_dirty"],
                suite_sha256=meta["suite_sha256"], evaluator_sha256=meta["evaluator_sha256"])


def row_fields(row: dict, dataset: str, case_id: str, start: datetime, end: datetime) -> dict:
    row_start, row_end = utc(row["start_time"]), utc(row["end_time"])
    if not start <= row_start <= row_end <= end:
        raise ValueError("Row timestamps outside experiment or reversed")
    timing = RowMetadata(latency_ms=row["latency_ms"])
    if row_start == row_end:
        # On Windows two UTC readings can fall in the same clock tick. Use only
        # the independently measured elapsed time, even for the very last row.
        elapsed = timedelta(milliseconds=timing.latency_ms)
        if not timedelta(0) < elapsed <= end - start:
            raise ValueError("No measurable row duration within the experiment")
        row_end = min(end, row_start + elapsed)
        row_start = row_end - elapsed
    return dict(row_id=str(uuid5(NAMESPACE_URL, f"{dataset}/{case_id}")),
                start_time=row_start.isoformat(), end_time=row_end.isoformat(),
                run_metadata=timing)
