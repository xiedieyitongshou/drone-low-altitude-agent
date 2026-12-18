"""Offline checks for the read-only LangSmith V2 command."""
import json
from uuid import uuid4

import httpx
import pytest

from scripts import query_langsmith_runs as query

PROJECT, ROOT, CHAIN, LLM = (str(uuid4()) for _ in range(4))
WINDOW = ["--start", "2026-12-17T08:00:00+08:00", "--end", "2026-12-18T00:00:00Z"]
TRACE = [*WINDOW, "--project-id", PROJECT, "--trace-id", ROOT]
SECRET = "PRIVATE_TEST_MARKER"


def node(uid, parents):
    return {"project_id": PROJECT, "trace_id": ROOT, "id": uid, "name": "step",
            "status": "SUCCESS", "parent_run_ids": parents, "thread_id": "opaque",
            "total_tokens": 14, "prompt_tokens": 10, "completion_tokens": 4}


@pytest.fixture
def mock_cloud(monkeypatch):
    monkeypatch.setattr(query, "upload_config", lambda: ("https://eu.api.smith.langchain.com",
                                                        {"x-api-key": SECRET, "X-Tenant-Id": PROJECT}))
    calls, replies = [], []

    def handler(request):
        assert request.method == "POST"
        assert str(request.url) == "https://eu.api.smith.langchain.com/api/v2/runs/query"
        assert request.headers["x-api-key"] == SECRET and request.headers["X-Tenant-Id"] == PROJECT
        assert SECRET.encode() not in request.content
        calls.append(json.loads(request.content))
        return replies.pop(0)

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(**{**kw, "transport": httpx.MockTransport(handler)}))
    return calls, replies


def test_reports_verify_ancestry_and_subtree_usage_across_pages(mock_cloud, tmp_path, capsys):
    calls, replies = mock_cloud
    primary = tmp_path / "smoke.json"
    direct = tmp_path / "direct.json"
    primary.write_text(json.dumps({"development_session": PROJECT, "runs": [
        {"id": ROOT, "trace_id": ROOT, "parent_run_id": None, "name": "step", "status": "success",
         "total_tokens": 14, "prompt_tokens": 10, "completion_tokens": 4,
         "metadata": {"thread_id": "opaque", "private": SECRET}},
        {"id": LLM, "trace_id": ROOT, "parent_run_id": CHAIN, "name": "step", "status": "error"},
    ]}), encoding="utf8")
    direct.write_text(json.dumps({"project_id": PROJECT, "root_id": ROOT, "runs": [
        {"id": CHAIN, "parent_run_id": ROOT, "name": "step", "status": "success"},
    ]}), encoding="utf8")
    replies.extend([
        httpx.Response(200, json={"items": [dict(node(LLM, [ROOT, CHAIN]), status="error")],
                                  "next_cursor": "opaque+/="}),
        httpx.Response(200, json={"items": [node(ROOT, None), node(CHAIN, [ROOT])]}),
    ])
    assert query.main([*WINDOW, "--reports", str(primary), str(direct)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "runs": 3, "roots": 1, "statuses": {"success": 2, "error": 1}, "differences": {}}
    first, second = calls
    assert first["project_ids"] == [PROJECT] and set(first["ids"]) == {ROOT, CHAIN, LLM}
    assert first["include_subtree_usage"] is True and first["page_size"] == 50
    assert first["min_start_time"] == "2026-12-17T00:00:00+00:00"
    assert first["max_start_time"] == "2026-12-18T00:00:00+00:00"
    assert all(field.isupper() for field in first["selects"])
    assert {"TOTAL_TOKENS", "PARENT_RUN_IDS", "THREAD_ID"} <= set(first["selects"])
    assert not {"INPUTS", "OUTPUTS", "EXTRA", "METADATA"} & set(first["selects"])
    assert not {"session", "id", "select", "limit", "cursor", "trace_id"} & first.keys()
    assert second == dict(first, cursor="opaque+/=")


def test_trace_mode_counts_only_root_usage(mock_cloud, capsys):
    calls, replies = mock_cloud
    replies.append(httpx.Response(200, json={"items": [node(ROOT, []), node(LLM, [ROOT])]}))
    assert query.main(TRACE) == 0
    assert calls[0]["trace_id"] == ROOT and "ids" not in calls[0]
    assert json.loads(capsys.readouterr().out)["usage"] == {
        "total_tokens": 14, "prompt_tokens": 10, "completion_tokens": 4}


def test_missing_or_changed_runs_fail_verification(mock_cloud, tmp_path, capsys):
    _, replies = mock_cloud
    path = tmp_path / "expected.json"
    path.write_text(json.dumps({"development_session": PROJECT, "runs": [
        {"id": ROOT, "trace_id": ROOT, "name": "step", "status": "error", "parent_run_id": None,
         "total_tokens": 17, "metadata": {"thread_id": "another"}},
        {"id": LLM, "trace_id": ROOT, "name": "step", "status": "success", "parent_run_id": ROOT},
    ]}), encoding="utf8")
    replies.append(httpx.Response(200, json={"items": [node(ROOT, None)]}))
    assert query.main([*WINDOW, "--reports", str(path)]) == 1
    assert json.loads(capsys.readouterr().out)["differences"] == {
        "status": 1, "thread_id": 1, "total_tokens": 1, "missing": 1}


@pytest.mark.parametrize("failure", ["cursor", "duplicate", "wrong_project", "legacy", "redirect", "unauthorized"])
def test_bad_responses_do_not_fall_back_or_leak(mock_cloud, capsys, failure):
    calls, replies = mock_cloud
    replies.append(httpx.Response(200, json={"items": [node(ROOT, [])], "next_cursor": "next"}))
    replies.append({
        "cursor": httpx.Response(200, json={"items": [], "next_cursor": "next"}),
        "duplicate": httpx.Response(200, json={"items": [node(ROOT, [])]}),
        "wrong_project": httpx.Response(200, json={"items": [dict(node(LLM, [ROOT]), project_id=SECRET)]}),
        "legacy": httpx.Response(200, json={"runs": [], "cursors": {}}),
        "redirect": httpx.Response(307, headers={"location": "https://offsite.invalid"}, text=SECRET),
        "unauthorized": httpx.Response(401, text=SECRET),
    }[failure])
    assert query.main(TRACE) == 2
    captured = capsys.readouterr()
    assert not captured.out and captured.err and SECRET not in captured.err
    assert len(calls) == 2


def test_invalid_time_range_or_empty_report_never_contacts_cloud(mock_cloud, tmp_path):
    calls, _ = mock_cloud
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"project_id": PROJECT, "runs": []}), encoding="utf8")
    assert query.main([*WINDOW, "--reports", str(empty)]) == 2
    assert query.main(["--start", "2026-12-17", *TRACE[2:]]) == 2
    assert query.main(["--start", "2026-12-19T00:00:00Z", *TRACE[2:]]) == 2
    assert not calls
