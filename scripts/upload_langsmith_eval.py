"""Publish one existing RAG report as paired LangSmith experiments. Offline by default."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, ValidationError

if __package__:
    from . import rag_eval
else:
    import rag_eval


DEFAULT_ENDPOINT = "https://api.smith.langchain.com"
CLOUD_ENDPOINTS = {f"https://{prefix}api.smith.langchain.com" for prefix in ("", "eu.", "apac.", "aws.", "azure.")}
RECEIPTS = rag_eval.PROJECT_ROOT / "data/eval-reports/langsmith-receipts"
ROW_METRICS = (
    "passed", "hit_value", "recall_value", "mrr_value", "metadata_filter_pass",
    "fallback_behavior_pass", "knowledge_type_pass", "excluded_knowledge_pass",
)
SUMMARY_METRICS = (
    "pass_rate", "hit_rate_at_k", "recall_at_k", "mrr", "metadata_filter_pass_rate",
    "permission_leakage_rate", "fallback_pass_rate",
)


# Explicit wire schema. Local reports also contain knowledge IDs, messages and
# nested retrieval metadata. None of those objects may be serialized directly.
class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)


class Inputs(WireModel):
    case_id: str = Field(pattern=r"^rag_[a-z0-9_]+$", max_length=100)
    category: str = Field(pattern=r"^[a-z0-9_]+$", max_length=50)


class Expected(WireModel):
    behavior: Literal["fallback", "retrieve", "exclude"]


class Actual(WireModel):
    retrieval_status: Literal["success", "rewritten_success", "fallback", "error", "skipped"]
    snippet_count: int = Field(ge=0)


class Score(WireModel):
    key: str
    score: float = Field(ge=0, le=1)


class RowMetadata(WireModel):
    latency_ms: float = Field(ge=0)


class Result(WireModel):
    row_id: str
    inputs: Inputs
    expected_outputs: Expected
    actual_outputs: Actual
    evaluation_scores: list[Score]
    start_time: str
    end_time: str
    run_metadata: RowMetadata


class ExperimentMetadata(WireModel):
    retriever: str
    batch_id: str
    git_sha: str | None = Field(pattern=r"^[0-9a-f]{40}$")
    git_dirty: bool | None
    suite_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    evaluator_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Experiment(WireModel):
    experiment_name: str
    dataset_name: str
    experiment_start_time: str
    experiment_end_time: str
    experiment_metadata: ExperimentMetadata
    summary_experiment_scores: list[Score]
    results: list[Result]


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


def make_result(row: dict, case: dict, dataset: str, start: datetime, end: datetime) -> Result:
    row_start, row_end = utc(row["start_time"]), utc(row["end_time"])
    if not start <= row_start <= row_end <= end:
        raise ValueError("Row timestamps outside experiment or reversed")
    if row["category"] != case["category"] or type(row["passed"]) is not bool:
        raise ValueError("Invalid case category or pass flag")
    checks = row["checks"]
    if row["passed"] is not checks["passed"]:
        raise ValueError("Inconsistent pass flag")
    # N/A is meaningful only for metrics with no positive reference documents.
    for key in ROW_METRICS:
        value = checks[key]
        if key in {"hit_value", "recall_value", "mrr_value"}:
            if (value is not None) != bool(case.get("expected_knowledge_ids")):
                raise ValueError("Metric availability contradicts fixture")
            if value is None:
                continue
        if key in {"recall_value", "mrr_value"}:
            if type(value) not in (int, float):
                raise ValueError("Expected numeric retrieval score")
        elif type(value) is not bool:
            raise ValueError("Expected boolean check")
    if case.get("expected_behavior", {}).get("final_status") == "fallback":
        behavior = "fallback"
    elif case.get("expected_knowledge_ids"):
        behavior = "retrieve"
    else:
        behavior = "exclude"
    return Result(
        row_id=str(uuid5(NAMESPACE_URL, f"{dataset}/{case['id']}")),
        inputs=Inputs(case_id=case["id"], category=case["category"]),
        expected_outputs=Expected(behavior=behavior),
        actual_outputs=Actual(retrieval_status=row["actual"]["retrieval_status"],
                              snippet_count=row["actual"]["snippet_count"]),
        evaluation_scores=scores(checks, ROW_METRICS),
        start_time=row_start.isoformat(), end_time=row_end.isoformat(),
        run_metadata=RowMetadata(latency_ms=row["latency_ms"]),
    )


def build_experiments(report: dict, compare: list[str]) -> list[Experiment]:
    """Determine the cohort from the fixture, never by intersecting observed IDs."""
    if len(compare) != 2 or len(set(compare)) != 2 or set(compare) - set(rag_eval.DEFAULT_RETRIEVERS):
        raise ValueError("Choose two different supported retrievers")
    meta = report.get("experiment")
    if not meta:
        raise ValueError("Missing experiment metadata. Generate a new timed RAG report.")
    start, end = utc(meta["start_time"]), utc(meta["end_time"])
    cases = json.loads(rag_eval.DEFAULT_CASES_PATH.read_text(encoding="utf-8-sig"))
    if rag_eval.json_digest(cases) != meta["suite_sha256"]:
        raise ValueError("Report does not match evals/rag/cases.json")
    if len({case["id"] for case in cases}) != len(cases):
        raise ValueError("Duplicate case IDs in fixture")

    applicable = {
        name: {c["id"] for c in cases if not c.get("retrievers") or name in c["retrievers"]}
        for name in compare
    }
    common = sorted(set.intersection(*applicable.values()))
    if not common:
        raise ValueError("No shared cases")
    by_id = {case["id"]: case for case in cases}
    cohort = [{k: v for k, v in by_id[cid].items() if k != "retrievers"} for cid in common]
    dataset = "drone-rag-common-v1-" + rag_eval.json_digest(cohort)[:16]
    indexed: dict[str, dict[str, dict]] = {name: {} for name in compare}
    for row in report["results"]:
        name = row["retriever"]
        if name not in indexed:
            continue
        cid = row["case_id"]
        if cid in indexed[name] or cid not in applicable[name]:
            raise ValueError(f"Duplicate or unexpected case for {name}")
        indexed[name][cid] = row

    experiments = []
    for name in compare:
        if indexed[name].keys() != applicable[name]:
            raise ValueError(f"Incomplete case coverage for {name}")
        metadata = ExperimentMetadata(
            retriever=name, batch_id=str(UUID(meta["batch_id"])), git_sha=meta["git_sha"],
            git_dirty=meta["git_dirty"], suite_sha256=meta["suite_sha256"],
            evaluator_sha256=meta["evaluator_sha256"],
        )
        rows = [indexed[name][cid] for cid in common]
        results = [make_result(r, by_id[r["case_id"]], dataset, start, end) for r in rows]
        summary = rag_eval.summarize_results(rows)
        revision = (metadata.git_sha or "unknown")[:8]
        experiments.append(Experiment(
            dataset_name=dataset, experiment_name=f"rag-{name}-{revision}-{metadata.batch_id}",
            experiment_start_time=start.isoformat(), experiment_end_time=end.isoformat(),
            experiment_metadata=metadata, summary_experiment_scores=scores(vars(summary), SUMMARY_METRICS),
            results=results,
        ))
    return experiments


def describe(experiments: list[Experiment]) -> dict:
    comparison = {}
    for exp in experiments:
        passed = {row.inputs.case_id: bool(s.score) for row in exp.results
                  for s in row.evaluation_scores if s.key == "passed"}
        comparison[exp.experiment_metadata.retriever] = {
            "experiment": exp.experiment_name, "rows": len(passed), "passed": sum(passed.values()),
            "failed_ids": sorted(cid for cid, ok in passed.items() if not ok),
        }
    left, right = comparison.values()
    return {
        "dataset": experiments[0].dataset_name, "experiments": comparison,
        "changed_pass_ids": sorted(set(left["failed_ids"]) ^ set(right["failed_ids"])),
        "row_fields": list(Result.model_fields), "inputs": list(Inputs.model_fields),
        "expected_outputs": list(Expected.model_fields), "actual_outputs": list(Actual.model_fields),
        "row_metrics": ROW_METRICS, "summary_metrics": SUMMARY_METRICS,
    }


def upload_config() -> tuple[str, dict[str, str]]:
    # Never read a key for a dry run. Process variables override this checkout's .env.
    env = {**dotenv_values(rag_eval.PROJECT_ROOT / ".env", interpolate=False), **os.environ}
    key = (env.get("LANGSMITH_API_KEY") or "").strip()
    if not key or not key.isascii() or not key.isprintable():
        raise ValueError("Missing or invalid LANGSMITH_API_KEY")
    endpoint = (env.get("LANGSMITH_ENDPOINT") or DEFAULT_ENDPOINT).strip().rstrip("/")
    if endpoint not in CLOUD_ENDPOINTS:
        raise ValueError("Use a supported LangSmith Cloud regional API base URL")
    headers = {"x-api-key": key}
    if workspace := (env.get("LANGSMITH_WORKSPACE_ID") or "").strip():
        headers["X-Tenant-Id"] = str(UUID(workspace))
    return endpoint, headers


def publish(experiments: list[Experiment], *, transport: httpx.BaseTransport | None = None) -> None:
    endpoint, headers = upload_config()
    RECEIPTS.mkdir(exist_ok=True, parents=True)
    dataset_id = None
    with httpx.Client(headers=headers, transport=transport, timeout=20, follow_redirects=False) as client:
        for exp in experiments:
            body = exp.model_dump(mode="json")
            digest = rag_eval.json_digest(body)
            # Keep names short on Windows. Keys can rotate without invalidating receipts.
            identity = [endpoint, headers.get("X-Tenant-Id"), exp.dataset_name, exp.experiment_name]
            path = RECEIPTS / f"{rag_eval.json_digest(identity)[:32]}.json"
            batch = {"digest": digest, "experiment_name": exp.experiment_name, "dataset_name": exp.dataset_name}
            # Reserve before POST. A timeout or a crash may happen after the server commits.
            try:
                with path.open("x", encoding="utf-8") as file:
                    json.dump({"state": "pending", **batch}, file)
            except FileExistsError:
                receipt = json.loads(path.read_text(encoding="utf-8"))
                if receipt.get("state") != "uploaded" or receipt.get("digest") != digest:
                    raise RuntimeError(f"Check this batch in LangSmith before retrying. Receipt: {path}")
                print(f"Already uploaded: {path}")
            else:
                try:
                    response = client.post(f"{endpoint}/api/v1/datasets/upload-experiment", json=body)
                except httpx.HTTPError:
                    raise RuntimeError(f"Upload outcome unknown. Check LangSmith and {path}") from None
                if not response.is_success:
                    if response.status_code in {400, 401, 403, 404, 422, 429}:
                        # A definite rejection can be retried with the same report.
                        path.unlink()
                        raise RuntimeError(f"LangSmith rejected the upload (HTTP {response.status_code})")
                    raise RuntimeError(f"HTTP {response.status_code}. Check LangSmith and {path}")
                try:
                    data = response.json()
                    receipt = {
                        "state": "uploaded", **batch,
                        "dataset_id": str(UUID(data["dataset"]["id"])),
                        "experiment_id": str(UUID(data["experiment"]["id"])),
                    }
                except (ValueError, TypeError, AttributeError, KeyError):
                    raise RuntimeError(f"Unconfirmed response. Check LangSmith and {path}") from None
                temp = path.with_suffix(".tmp")
                temp.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
                temp.replace(path)
                print(f"Uploaded: {path}")
            if dataset_id is not None and receipt["dataset_id"] != dataset_id:
                raise RuntimeError("LangSmith returned different datasets for the comparison")
            dataset_id = receipt["dataset_id"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--compare", default="tfidf,hybrid", help="Two comma-separated retrievers")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Validate offline (default)")
    mode.add_argument("--upload", action="store_true", help="Publish the two redacted experiments")
    mode.add_argument("--preview", action="store_true", help="Print only sanitized request bodies offline")
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_text(encoding="utf-8-sig"))
        experiments = build_experiments(report, [s.strip() for s in args.compare.split(",")])
        if args.preview:
            print(json.dumps([exp.model_dump(mode="json") for exp in experiments], indent=2))
            return 0
        print(json.dumps({"mode": "upload" if args.upload else "dry-run", **describe(experiments)}, indent=2))
        if args.upload:
            publish(experiments)
        return 0
    except (KeyError, TypeError, AttributeError, OverflowError, ValidationError, json.JSONDecodeError):
        print("Invalid RAG report or receipt. Check fields, types, and UTC times.", file=sys.stderr)
    except (ValueError, RuntimeError, OSError) as error:
        print(f"Cannot publish: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
