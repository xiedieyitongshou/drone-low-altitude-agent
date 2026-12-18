"""Local timing and run identity shared by the offline evaluators. No network or keys."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def json_digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _git_version() -> tuple[str | None, bool | None]:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=PROJECT_ROOT, timeout=5, stderr=subprocess.DEVNULL,
        ).decode("utf-8", errors="replace").strip()

    try:
        return git("rev-parse", "HEAD"), bool(git("status", "--porcelain"))
    except (OSError, subprocess.SubprocessError):
        # An exported source tree or a container can still run the offline eval.
        return None, None


class EvalResults(list[dict[str, Any]]):
    """Keep the run identity with its rows until write_reports, even across checkouts."""

    def __init__(self, cases: list[dict[str, Any]], evaluator: str) -> None:
        super().__init__()
        sha, dirty = _git_version()
        self.experiment = {
            "batch_id": str(uuid4()),
            "git_sha": sha,
            "git_dirty": dirty,
            "suite_sha256": json_digest(cases),
            "evaluator_sha256": hashlib.sha256(Path(evaluator).read_bytes()).hexdigest(),
            "start_time": utc_now(),
        }

    def finish(self) -> None:
        self.experiment["end_time"] = utc_now()


def begin_row() -> tuple[str, float]:
    return utc_now(), perf_counter()


def finish_row(row: dict, begin: tuple[str, float]) -> None:
    row.update(start_time=begin[0], end_time=utc_now(), latency_ms=(perf_counter() - begin[1]) * 1000)


def offline_summary(
    title: str,
    json_name: str,
    groups: dict[str, tuple[float, list[dict[str, Any]]]],
    experiment_url: str | None = None,
) -> str:
    lines = [
        f"# {title}", "",
        "| Scope | Passed | Pass rate | Failed IDs |",
        "| --- | ---: | ---: | --- |",
    ]
    for name, (rate, rows) in groups.items():
        failed = [
            str(row["case_id"]) + (f"-turn-{row['turn_index']}" if "turn_index" in row else "")
            for row in rows if not row["passed"]
        ]
        ids = ", ".join(f"`{cid}`" for cid in failed) or "—"
        lines.append(f"| {name} | {len(rows) - len(failed)}/{len(rows)} | {rate:.2%} | {ids} |")
    lines.extend(["", f"[{json_name}]({json_name})"])
    if experiment_url:
        if not re.fullmatch(r"https://(?:[a-z0-9-]+\.)*smith\.langchain\.com/[^\s()<>]+", experiment_url):
            raise ValueError("Expected a LangSmith experiment URL")
        lines.extend(["", f"[LangSmith experiment]({experiment_url})"])
    return "\n".join(lines) + "\n"
