"""Map completed local evaluations to allowlisted LangSmith experiment rows."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import Field

from scripts import failure_recovery_eval, multi_turn_state_eval, semantic_parser_eval, tool_calling_eval
from scripts.eval_reporting import json_digest
from scripts.langsmith_eval_common import (
    ExperimentBase, Revision, TimedResult, WireModel, revision, row_fields, scores, utc,
)

STANDARD = {
    "tool_calling": tool_calling_eval,
    "failure_recovery": failure_recovery_eval,
    "multi_turn_state": multi_turn_state_eval,
}
SUITES = (*STANDARD, "semantic_parser")
# Only these named scalar checks are scores. Some diagnostic checks are not gates.
CHECKS = {
    "tool_calling": (
        "intent_pass", "expected_tools_hit", "no_unexpected_tools", "fallback_pass", "exact_tool_match",
        "clarification_pass", "guardrail_pass", "error_code_pass", "parsed_fields_pass", "tool_input_pass",
    ),
    "failure_recovery": (
        "success_pass", "failure_type_pass", "recovery_action_pass", "retryable_pass",
        "fallback_decision_pass", "error_code_pass", "message_keywords_pass", "no_fabrication_pass",
        "trace_event_pass", "trace_error_pass", "trace_tool_pass", "structured_error_pass",
        "permission_bypass_pass",
    ),
    "multi_turn_state": (
        "intent_pass", "action_pass", "tool_pass", "state_pass", "tool_input_pass",
        "inheritance_pass", "override_pass", "modified_fields_pass", "invalidated_tools_pass",
        "missing_fields_pass", "no_context_pollution", "clarification_continuation_pass", "session_isolation_pass",
    ),
}
OPTIONAL = {"clarification_pass", "guardrail_pass", "error_code_pass",
            "clarification_continuation_pass", "session_isolation_pass"}
INTENTS = {"evaluate", "compare", "recommend", "history", "explain", "knowledge"}
RECOVERY = {"fail_fast", "ask_clarification", "deny", "direct_response", "retry"}
STATUS = {"ready", "needs_clarification", "blocked", "unsupported", "failure"}


class AgentInputs(WireModel):
    case_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,120}$")
    category: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class AgentResult(TimedResult):
    inputs: AgentInputs
    expected_outputs: dict[str, str]
    actual_outputs: dict[str, str | bool]


class AgentMetadata(Revision):
    suite: Literal["tool_calling", "failure_recovery", "multi_turn_state", "semantic_parser"]
    mode: Literal["runtime_fixture", "runtime_live_tools", "injected", "session_fixture",
                  "rule", "qwen", "deepseek"]
    cohort: Literal["pilot", "full"]


class AgentExperiment(ExperimentBase):
    experiment_metadata: AgentMetadata
    results: list[AgentResult]


def _enum(value, allowed: set[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "other"


def _standard(suite: str, path: Path):
    runner = STANDARD[suite]
    cases = json.loads(runner.DEFAULT_CASES_PATH.read_text(encoding="utf-8-sig"))
    report = json.loads(path.read_text(encoding="utf-8-sig"))
    meta, rows = report["experiment"], report["results"]
    if meta["suite_sha256"] != json_digest(cases) or not rows:
        raise ValueError("Report does not match the local fixture")
    multiple = suite == "multi_turn_state"
    if multiple and any(not case["turns"] for case in cases):
        raise ValueError("Empty dialogue")
    expected = [(case["id"], case["category"], i) for case in cases
                for i in (range(1, len(case["turns"]) + 1) if multiple else [None])]
    actual = [(r["case_id"], r["category"], r.get("turn_index")) for r in rows]
    if actual != expected or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Missing, duplicate or out-of-order cases/turns")
    if suite == "tool_calling":
        modes = {r["execution_mode"] for r in rows}
        if len(modes) != 1 or not modes <= {"runtime_fixture", "runtime_live_tools"}:
            raise ValueError("Mixed or invalid tool execution modes")
        mode = modes.pop()
        for row, case in zip(rows, cases, strict=True):
            if bool(case.get("continuation")) != ("continuation_pass" in row["checks"]):
                raise ValueError("Inconsistent continuation coverage")
    else:
        mode = "session_fixture" if multiple else "injected"

    # Reuse the original denominators, including per-field counters on multi-turn suites.
    summary = runner.summarize_results(cases, rows) if multiple else runner.summarize_results(rows)
    if vars(summary) != report["summary"]:
        raise ValueError("Summary differs from the recorded results")
    rates = {k: v for k, v in vars(summary).items() if not k.startswith("total_") and k != "category_pass_rate"}
    return meta, mode, "full", rows, rates


def _semantic(path: Path):
    if not path.name.endswith("-results.jsonl"):
        raise ValueError("Expected a completed semantic *-results.jsonl file")
    prefix = path.name.removesuffix("-results.jsonl")
    meta_bytes = path.with_name(prefix + "-metadata.json").read_bytes()
    meta = json.loads(meta_bytes)
    summary = json.loads(path.with_name(prefix + "-summary.json").read_bytes())
    experiment = summary["experiment"]
    data = path.read_bytes()
    if (summary["source_unchanged"] is not True
            or summary["metadata_sha256"] != hashlib.sha256(meta_bytes).hexdigest()
            or summary["results_sha256"] != hashlib.sha256(data).hexdigest()
            or experiment["batch_id"] != meta["batch_id"]
            or experiment["evaluator_sha256"] != meta["runner_sha256"]
            or experiment["suite_sha256"] != meta["suite_sha256"]
            or meta["suite_sha256"] != semantic_parser_eval.sha(semantic_parser_eval.SUITE)
            or meta["score_function_sha256"] != semantic_parser_eval.score_fingerprint()):
        raise ValueError("Incomplete or mixed semantic artifacts, fixture or scorer mismatch")
    pilot, arm = meta["pilot"], meta["arm"]
    if (type(pilot) is not bool or arm not in {"rule", "deepseek", "qwen"}
            or prefix != arm + ("-pilot" if pilot else "")):
        raise ValueError("Invalid semantic cohort or arm")
    suite = json.loads(semantic_parser_eval.SUITE.read_text(encoding="utf-8"))
    expected = {c["id"]: (c["category"], c["policy"], None) for c in suite["cases"]
                if not pilot or c["id"] in semantic_parser_eval.PILOT_IDS}
    for session in suite["sessions"][:1] if pilot else suite["sessions"]:
        for n, turn in enumerate(session["turns"], 1):
            expected[f"{session['id']}-turn-{n}"] = ("multiturn", turn["policy"], n)
    rows = [json.loads(line) for line in data.splitlines()]
    if len(rows) != len(expected) or {r["id"] for r in rows} != expected.keys():
        raise ValueError("Incomplete semantic cohort")
    for row in rows:
        if (row["category"], row["policy"], row["turn"]) != expected[row["id"]]:
            raise ValueError("Invalid semantic row identity")
        if type(row["wrong_ready"]) is not bool or type(row["seconds"]) not in {float, int}:
            raise ValueError("Invalid semantic scores")
        row.update(case_id=row["id"], latency_ms=row["seconds"] * 1000)
    overall = semantic_parser_eval.stats(rows)
    if overall != summary["overall"]:
        raise ValueError("Semantic summary mismatch")
    return experiment, arm, "pilot" if pilot else "full", rows, {
        "accuracy": overall["accuracy"], "wrong_ready_rate": overall["wrong_ready"] / overall["n"],
    }


def _result(suite, row, dataset, start, end):
    cid = row["case_id"]
    if suite == "multi_turn_state":
        cid = f"{cid}-turn-{row['turn_index']}"
    if type(row["passed"]) is not bool:
        raise ValueError("Expected boolean pass flag")
    values = {"passed": row["passed"]}
    if suite == "semantic_parser":
        values["wrong_ready"] = row["wrong_ready"]
        expected = {"policy": _enum(row["policy"], {"block", "invalid", "exact"})}
        actual = {"status": _enum(row.get("result", {}).get("status", "failure"), STATUS)}
    else:
        checks = row["checks"]
        if "passed" in checks and checks["passed"] is not row["passed"]:
            raise ValueError("Conflicting pass flags")
        keys = CHECKS[suite]
        if suite == "tool_calling" and "continuation_pass" in checks:
            keys += ("continuation_pass",)
        for key in keys:
            flag = checks[key]
            if type(flag) is not bool and not (flag is None and key in OPTIONAL):
                raise ValueError("Invalid check value")
            values[key] = flag
        if suite == "failure_recovery":
            expected = {"recovery_action": _enum(row["expected"]["recovery_action"], RECOVERY)}
            actual = {"recovery_action": _enum(row["actual"]["recovery_action"], RECOVERY)}
        else:
            expected = {"intent": _enum(row["expected_intent"], INTENTS)}
            actual = {"intent": _enum(row["actual_intent"], INTENTS)}
    return AgentResult(
        **row_fields(row, dataset, cid, start, end),
        inputs=AgentInputs(case_id=cid, category=row["category"]),
        expected_outputs=expected, actual_outputs={**actual, "passed": row["passed"]},
        evaluation_scores=scores(values, tuple(values)),
    )


def build_experiment(suite: str, path: Path) -> AgentExperiment:
    meta, mode, cohort, rows, rates = (_semantic(path) if suite == "semantic_parser" else _standard(suite, path))
    metadata = AgentMetadata(**revision(meta), suite=suite, mode=mode, cohort=cohort)
    start, end = utc(meta["start_time"]), utc(meta["end_time"])
    dataset = f"drone-{suite}-{cohort}-v1-{metadata.suite_sha256[:16]}"
    results = [_result(suite, row, dataset, start, end) for row in rows]
    short_sha = (metadata.git_sha or "unknown")[:8]
    return AgentExperiment(
        dataset_name=dataset, experiment_name=f"{suite}-{mode}-{cohort}-{short_sha}-{metadata.batch_id}",
        experiment_start_time=start.isoformat(), experiment_end_time=end.isoformat(),
        experiment_metadata=metadata, summary_experiment_scores=scores(rates, tuple(rates)), results=results,
    )


def describe(exp: AgentExperiment) -> dict:
    failed = [row.inputs.case_id for row in exp.results if not row.actual_outputs["passed"]]
    return {"dataset": exp.dataset_name, "experiment": exp.experiment_name,
            "rows": len(exp.results), "passed": len(exp.results) - len(failed), "failed_ids": failed}
