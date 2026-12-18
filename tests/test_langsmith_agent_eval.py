"""Offline checks for the four additional LangSmith external experiment suites."""
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from scripts import langsmith_agent_eval as agent
from scripts import upload_langsmith_eval as upload
from scripts.langsmith_eval_common import row_fields

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = "PRIVATE_SENTINEL_DO_NOT_UPLOAD"


@pytest.fixture(scope="module")
def reports(tmp_path_factory):
    directory = tmp_path_factory.mktemp("evals")
    paths = {}
    for suite, runner in agent.STANDARD.items():
        summary, rows = runner.run_eval()
        runner.write_reports(summary, rows, directory)
        paths[suite] = directory / f"{suite}_eval.json"
    for pilot in (True, False):
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/semantic_parser_eval.py"), "--arm", "rule",
             "--output-dir", str(directory), *(["--pilot"] if pilot else [])],
            env={**os.environ, "LANGSMITH_TRACING": "false", "PYTHONIOENCODING": "utf-8"},
            cwd=ROOT, stdout=subprocess.DEVNULL, timeout=90, check=True,
        )
        paths["pilot" if pilot else "semantic_parser"] = directory / (
            "rule-pilot-results.jsonl" if pilot else "rule-results.jsonl"
        )
    return paths


def metrics(scores):
    return {s.key: s.score for s in scores}


def save(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("position", [0, 4, 10])
def test_same_clock_tick_uses_measured_duration_inside_experiment(position):
    start = datetime(2026, 12, 18, tzinfo=timezone.utc)
    end = start + timedelta(milliseconds=10)
    stamp = (start + timedelta(milliseconds=position)).isoformat()
    row = {"start_time": stamp, "end_time": stamp, "latency_ms": 0.342}
    sent = row_fields(row, "dataset", "case", start, end)
    a, b = (datetime.fromisoformat(sent[key]) for key in ("start_time", "end_time"))
    assert start <= a < b <= end and b - a == timedelta(microseconds=342)
    assert row["start_time"] == row["end_time"] == stamp
    for invalid in (0, 11):
        with pytest.raises(ValueError):
            row_fields({**row, "latency_ms": invalid}, "dataset", "case", start, end)


@pytest.mark.parametrize("suite,n", [("tool_calling", 9), ("failure_recovery", 7), ("multi_turn_state", 15)])
def test_standard_rows_keep_local_scores_and_safe_fields(reports, tmp_path, suite, n):
    report = json.loads(reports[suite].read_bytes())
    for row in report["results"]:
        row.update(input=PRIVATE, trace_id=PRIVATE, trace_events=[PRIVATE], session_id=PRIVATE)
        row["checks"]["unknown"] = PRIVATE
    if suite == "failure_recovery":
        report["results"][0]["actual"]["message"] = PRIVATE
    path = save(tmp_path / "eval.json", report)
    exp = agent.build_experiment(suite, path)
    assert len({r.row_id for r in exp.results}) == n
    assert PRIVATE not in exp.model_dump_json()
    assert metrics(exp.summary_experiment_scores)["pass_rate"] == report["summary"]["pass_rate"]
    for local, sent in zip(report["results"], exp.results, strict=True):
        assert sent.actual_outputs["passed"] is local["passed"]
        assert metrics(sent.evaluation_scores)["passed"] == local["passed"]
        assert sent.run_metadata.latency_ms == local["latency_ms"]
        assert set(sent.inputs.model_dump()) == {"case_id", "category"}
    report["experiment"].update(batch_id=str(uuid4()), git_sha="c" * 40)
    second = agent.build_experiment(suite, save(path, report))
    assert exp.dataset_name == second.dataset_name
    assert exp.experiment_name != second.experiment_name
    assert exp.results == second.results


def test_tool_diagnostic_does_not_override_pass_and_na_is_omitted(reports, tmp_path):
    report = json.loads(reports["tool_calling"].read_bytes())
    rows = report["results"]
    rows[0]["checks"]["exact_tool_match"] = False
    report["summary"] = vars(agent.tool_calling_eval.summarize_results(rows))
    exp = agent.build_experiment("tool_calling", save(tmp_path / "tool.json", report))
    first = metrics(exp.results[0].evaluation_scores)
    assert first["passed"] == 1 and first["exact_tool_match"] == 0
    assert "clarification_pass" not in first
    assert sum("continuation_pass" in metrics(row.evaluation_scores) for row in exp.results) == 1


def test_multi_turn_counts_fields_and_keeps_failures(reports, tmp_path):
    runner = agent.multi_turn_state_eval
    cases = json.loads(runner.DEFAULT_CASES_PATH.read_text(encoding="utf-8-sig"))
    report = json.loads(reports["multi_turn_state"].read_bytes())
    rows = report["results"]
    rows[0]["checks"]["state_matches"]["location"] = False
    rows[0]["checks"].update(state_pass=False, passed=False)
    rows[0]["passed"] = False
    report["summary"] = vars(runner.summarize_results(cases, rows))
    exp = agent.build_experiment("multi_turn_state", save(tmp_path / "multi.json", report))
    summary = metrics(exp.summary_experiment_scores)
    assert summary["state_match_accuracy"] == report["summary"]["state_match_accuracy"] != summary["pass_rate"]
    assert agent.describe(exp)["failed_ids"] == [rows[0]["case_id"] + "-turn-1"]


@pytest.mark.parametrize("bad", ["partial", "duplicate", "wrong_fixture", "wrong_time", "mixed", "score"])
def test_invalid_report_rejected_before_upload(reports, tmp_path, bad):
    report = json.loads(reports["tool_calling"].read_bytes())
    rows = report["results"]
    if bad == "partial":
        rows.pop()
    elif bad == "duplicate":
        rows[1] = rows[0]
    elif bad == "wrong_fixture":
        report["experiment"]["suite_sha256"] = "f" * 64
    elif bad == "wrong_time":
        rows[0]["start_time"] = "2001-01-01T00:00:00Z"
    elif bad == "mixed":
        rows[0]["execution_mode"] = "runtime_live_tools"
    else:
        rows[0]["passed"] = False
    with pytest.raises(ValueError):
        agent.build_experiment("tool_calling", save(tmp_path / "bad.json", report))


def test_semantic_pilot_separate_and_full_scores_match(reports):
    full = agent.build_experiment("semantic_parser", reports["semantic_parser"])
    pilot = agent.build_experiment("semantic_parser", reports["pilot"])
    assert full.dataset_name != pilot.dataset_name
    assert len(pilot.results) == 9 and len(full.results) == 189
    assert {r.row_id for r in full.results}.isdisjoint(r.row_id for r in pilot.results)
    local = [json.loads(line) for line in reports["semantic_parser"].read_bytes().splitlines()]
    overall = agent.semantic_parser_eval.stats(local)
    assert metrics(full.summary_experiment_scores) == {
        "accuracy": round(overall["accuracy"], 4),
        "wrong_ready_rate": round(overall["wrong_ready"] / len(local), 4),
    }
    for row, sent in zip(local, full.results, strict=True):
        assert metrics(sent.evaluation_scores) == {k: row[k] for k in ("passed", "wrong_ready")}
        assert set(sent.actual_outputs) == {"passed", "status"}
        assert set(sent.expected_outputs) == {"policy"}
        assert sent.run_metadata.latency_ms == row["seconds"] * 1000


@pytest.mark.parametrize("change", ["private", "truncated", "mixed", "incomplete", "different_scorer"])
def test_semantic_completion_and_redaction(reports, tmp_path, change):
    src = reports["pilot"]
    path = tmp_path / src.name
    meta_path = tmp_path / "rule-pilot-metadata.json"
    summary_path = tmp_path / "rule-pilot-summary.json"
    meta = json.loads(src.with_name(meta_path.name).read_bytes())
    summary = json.loads(src.with_name(summary_path.name).read_bytes())
    rows = [json.loads(line) for line in src.read_bytes().splitlines()]
    if change == "private":
        rows[0].update(context=PRIVATE, calls=[{"response": PRIVATE}], raw_payload=PRIVATE,
                       errors=[PRIVATE], exception=PRIVATE, result={"status": PRIVATE})
        meta.update(project_prompt=PRIVATE)
        summary["overall"] = agent.semantic_parser_eval.stats(rows)
    elif change == "mixed":
        meta["batch_id"] = str(uuid4())
    elif change == "incomplete":
        rows.pop()
    elif change == "different_scorer":
        meta["score_function_sha256"] = "d" * 64
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    save(meta_path, meta)
    summary.update(results_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                   metadata_sha256=hashlib.sha256(meta_path.read_bytes()).hexdigest())
    save(summary_path, summary)
    if change == "private":
        assert PRIVATE not in agent.build_experiment("semantic_parser", path).model_dump_json()
        return
    if change == "truncated":
        path.write_bytes(path.read_bytes()[:-10])
    with pytest.raises(ValueError):
        agent.build_experiment("semantic_parser", path)


@pytest.mark.parametrize("suite", agent.SUITES)
def test_cli_preview_offline_and_same_body_uploaded_once(reports, tmp_path, suite, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("Preview must not read credentials, contact LangSmith or re-run an evaluator")

    monkeypatch.setattr(upload, "upload_config", forbidden)
    for runner in agent.STANDARD.values():
        monkeypatch.setattr(runner, "run_eval", forbidden)
    monkeypatch.setattr(agent.semantic_parser_eval, "main", forbidden)
    monkeypatch.setattr(sys, "argv", ["publish", "--suite", suite, "--report", str(reports[suite]), "--preview"])
    with monkeypatch.context() as offline:
        offline.setattr(httpx.Client, "post", forbidden)
        assert upload.main() == 0
    preview = json.loads(capsys.readouterr().out)
    monkeypatch.setattr(upload, "RECEIPTS", tmp_path / "receipts")
    monkeypatch.setattr(upload, "upload_config", lambda: (upload.DEFAULT_ENDPOINT, {"x-api-key": "test"}))
    sent = []

    def receive(request):
        assert request.url.path == "/api/v1/datasets/upload-experiment"
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"dataset": {"id": str(uuid4())}, "experiment": {"id": str(uuid4())}})

    exp = agent.build_experiment(suite, reports[suite])
    for _ in range(2):
        upload.publish([exp], transport=httpx.MockTransport(receive))
    assert sent == preview
