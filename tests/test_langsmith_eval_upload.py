"""Offline contract checks for the external RAG experiment importer."""
from copy import deepcopy
import json
import sys
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError

from scripts import rag_eval, upload_langsmith_eval as upload

PAIR = ["tfidf", "hybrid"]
SECRET = "PRIVATE_SENTINEL_NEVER_UPLOAD"


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    directory = tmp_path_factory.mktemp("rag")
    summaries, rows = rag_eval.run_eval(retriever_names=PAIR)
    rag_eval.write_reports(summaries, rows, directory)
    return json.loads((directory / "rag_eval.json").read_text(encoding="utf-8"))


@pytest.fixture
def report(baseline):
    return deepcopy(baseline)


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(upload, "RECEIPTS", tmp_path / "receipts")
    monkeypatch.setattr(upload, "dotenv_values", lambda *args, **kwargs: {})
    for name in ("LANGSMITH_API_KEY", "LANGSMITH_ENDPOINT", "LANGSMITH_WORKSPACE_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(rag_eval, "run_eval", lambda *a, **kw: pytest.fail("upload reran eval"))
    monkeypatch.setattr(rag_eval, "build_eval_retriever", lambda *a, **kw: pytest.fail("rebuilt retriever"))


def test_pair_uses_shared_ids_and_conditional_denominators(report):
    tfidf, hybrid = upload.build_experiments(report, PAIR)
    assert tfidf.dataset_name == hybrid.dataset_name
    assert len(tfidf.results) == len(hybrid.results) == 9
    assert [r.row_id for r in tfidf.results] == [r.row_id for r in hybrid.results]
    assert len({UUID(r.row_id) for r in tfidf.results}) == 9
    assert all(UUID(r.row_id).version == 5 for r in tfidf.results)
    assert {r.inputs.case_id for r in tfidf.results}.isdisjoint({"rag_faq_general_001", "rag_hybrid_metadata_001"})
    assert len(report["results"]) == 20
    for experiment in (tfidf, hybrid):
        name = experiment.experiment_metadata.retriever
        original = {r["case_id"]: r for r in report["results"] if r["retriever"] == name}
        selected = [original[r.inputs.case_id] for r in experiment.results]
        summary = rag_eval.summarize_results(selected)
        actual = {s.key: s.score for s in experiment.summary_experiment_scores}
        assert actual == {key: vars(summary)[key] for key in upload.SUMMARY_METRICS if vars(summary)[key] is not None}
        for result in experiment.results:
            orig = original[result.inputs.case_id]
            assert result.run_metadata.latency_ms == orig["latency_ms"]
            assert {s.key: s.score for s in result.evaluation_scores} == {
                k: float(orig["checks"][k]) for k in upload.ROW_METRICS if orig["checks"][k] is not None
            }
    # A new code version or run changes experiment names, never the matched examples.
    report["experiment"].update(git_sha="f" * 40, batch_id=str(uuid4()))
    report["results"].reverse()
    again = upload.build_experiments(report, PAIR[::-1])[1]
    assert again.experiment_name != tfidf.experiment_name
    assert again.dataset_name == tfidf.dataset_name
    assert again.results == tfidf.results


def test_reject_empty_intersection_or_duplicate_fixture(report, tmp_path, monkeypatch):
    path = tmp_path / "cases.json"
    monkeypatch.setattr(rag_eval, "DEFAULT_CASES_PATH", path)
    cases = [{"id": name, "retrievers": [name]} for name in PAIR]
    for fixture, reason in [(cases, "No shared"), (cases * 2, "Duplicate")]:
        path.write_text(json.dumps(fixture), encoding="utf-8")
        report["experiment"]["suite_sha256"] = rag_eval.json_digest(fixture)
        with pytest.raises(ValueError, match=reason):
            upload.build_experiments(report, PAIR)


@pytest.mark.parametrize("problem", [
    "old", "missing", "missing_both", "missing_exclusive", "duplicate", "unknown",
    "changed_fixture", "time_missing", "time_order", "timezone", "bad_status", "invalid_score", "inconsistent",
    "null_score", "injected_text",
])
def test_malformed_report_never_opens_client(problem, report, monkeypatch, tmp_path):
    rows = report["results"]
    row = rows[-2]  # Fail in the second experiment, before the first HTTP request.
    if problem == "old":
        del report["experiment"]
    elif problem == "missing":
        rows.remove(row)
    elif problem == "missing_both":
        report["results"] = [r for r in rows if r["case_id"] != "rag_wind_survey_001"]
    elif problem == "missing_exclusive":
        report["results"] = [r for r in rows if r["case_id"] != "rag_hybrid_metadata_001"]
    elif problem == "duplicate":
        rows.append(row)
    elif problem == "unknown":
        row["case_id"] = "rag_unknown"
    elif problem == "changed_fixture":
        report["experiment"]["suite_sha256"] = "f" * 64
    elif problem == "time_missing":
        del row["end_time"]
    elif problem == "time_order":
        row["start_time"] = "2099-01-01T00:00:00Z"
    elif problem == "timezone":
        row["start_time"] = "2026-12-17T00:00:00"
    elif problem == "bad_status":
        row["actual"]["retrieval_status"] = SECRET
    elif problem == "invalid_score":
        row["checks"]["recall_value"] = 1.2
    elif problem == "null_score":
        row["checks"]["fallback_behavior_pass"] = None
    elif problem == "injected_text":
        report["experiment"]["git_sha"] = SECRET
    else:
        row["passed"] = not row["passed"]
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["upload", "--report", str(path), "--upload"])
    monkeypatch.setattr(upload, "upload_config", lambda: pytest.fail("attempted upload"))
    assert upload.main() == 1


@pytest.mark.parametrize("option", [[], ["--dry-run"], ["--preview"]])
def test_offline_modes_never_read_key_or_use_network(option, report, tmp_path, monkeypatch, capsys):
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["upload", "--report", str(path), *option])
    monkeypatch.setattr(upload, "dotenv_values", lambda *a, **kw: pytest.fail("read secrets"))
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: pytest.fail("used network"))
    assert upload.main() == 0
    data = json.loads(capsys.readouterr().out)
    if option == ["--preview"]:
        assert [len(exp["results"]) for exp in data] == [9, 9]
    else:
        assert data["mode"] == "dry-run"
        assert data["experiments"]["hybrid"]["rows"] == 9
    assert not upload.RECEIPTS.exists()


def test_rejects_missing_key_and_offsite_destinations(monkeypatch):
    with pytest.raises(ValueError, match="LANGSMITH_API_KEY"):
        upload.upload_config()
    monkeypatch.setenv("LANGSMITH_API_KEY", SECRET)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com.invalid")
    with pytest.raises(ValueError, match="regional"):
        upload.upload_config()
    with pytest.raises(ValidationError):
        upload.Inputs(case_id="rag_valid", category="permission", query=SECRET)


def test_config_accepts_single_workspace_and_process_overrides(monkeypatch):
    monkeypatch.setattr(upload, "dotenv_values", lambda *a, **kw: {"LANGSMITH_API_KEY": "dotenv-only"})
    monkeypatch.setenv("LANGSMITH_API_KEY", SECRET)
    assert upload.upload_config() == ("https://api.smith.langchain.com", {"x-api-key": SECRET})
    monkeypatch.setenv("LANGSMITH_WORKSPACE_ID", "invalid")
    with pytest.raises(ValueError):
        upload.upload_config()


def test_upload_redacts_and_resumes_after_one_failure(report, monkeypatch, capsys):
    workspace, dataset = str(uuid4()), str(uuid4())
    monkeypatch.setenv("LANGSMITH_API_KEY", SECRET)
    monkeypatch.setenv("LANGSMITH_WORKSPACE_ID", workspace)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://apac.api.smith.langchain.com/")
    for row in report["results"]:
        row["actual"].update(retrieval_message=SECRET, retrieval_metadata={"text": SECRET})
        row["checks"]["matched_ids"] = [SECRET]
        row["access_context"] = {"user_id": SECRET}
    report["experiment"]["prompt"] = SECRET
    experiments = upload.build_experiments(report, PAIR)
    sent = []

    def handler(request):
        assert request.method == "POST"
        assert str(request.url) == "https://apac.api.smith.langchain.com/api/v1/datasets/upload-experiment"
        assert request.headers["x-api-key"] == SECRET and request.headers["x-tenant-id"] == workspace
        assert SECRET.encode() not in request.content
        assert not any(s in request.content for s in (b"knowledge_ids", b"user_id", b"tenant_id", b"metadata_list"))
        body = json.loads(request.content)
        sent.append(body["experiment_metadata"]["retriever"])
        if len(sent) == 2:
            return httpx.Response(403, text=SECRET)
        return httpx.Response(200, json={"dataset": {"id": dataset}, "experiment": {"id": str(uuid4())}})

    transport = httpx.MockTransport(handler)
    with pytest.raises(RuntimeError, match="403") as caught:
        upload.publish(experiments, transport=transport)
    assert SECRET not in str(caught.value)
    upload.publish(experiments, transport=transport)
    upload.publish(experiments, transport=transport)
    assert sent == ["tfidf", "hybrid", "hybrid"]
    receipts = [p.read_text(encoding="utf-8") for p in upload.RECEIPTS.rglob("*.json")]
    assert len(receipts) == 2
    assert all(json.loads(r)["dataset_id"] == dataset and SECRET not in r for r in receipts)
    assert SECRET not in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["timeout", "server", "invalid_response"])
def test_unknown_delivery_stops_repost(failure, report, monkeypatch):
    monkeypatch.setenv("LANGSMITH_API_KEY", SECRET)
    requests = []

    def handler(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout(SECRET)
        return httpx.Response(500 if failure == "server" else 200, text=SECRET)

    experiments = upload.build_experiments(report, PAIR)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="Check") as caught:
            upload.publish(experiments, transport=httpx.MockTransport(handler))
        assert SECRET not in str(caught.value)
    assert len(requests) == 1
