"""Read a LangSmith trace or verify existing development reports using the V2 runs API."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import httpx

if __package__:
    from .upload_langsmith_eval import upload_config
else:
    from upload_langsmith_eval import upload_config


TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
SELECTS = ["ID", "PROJECT_ID", "TRACE_ID", "NAME", "STATUS", "PARENT_RUN_IDS", "THREAD_ID",
           *(key.upper() for key in TOKEN_FIELDS)]


def query_runs(project_id: UUID, *, start: datetime, end: datetime, trace_id: UUID | None = None,
               run_ids: list[UUID] | None = None, transport: httpx.BaseTransport | None = None) -> dict:
    """Fetch only the requested IDs. Never request raw inputs, outputs or arbitrary metadata."""
    if not start.tzinfo or not end.tzinfo or start >= end:
        raise ValueError("Expected an increasing, timezone-aware interval")
    if bool(trace_id) == bool(run_ids):
        raise ValueError("Specify one trace or a non-empty collection of run IDs")

    requested = {str(uid) for uid in run_ids or []}
    body = {
        "project_ids": [str(project_id)],
        "min_start_time": start.astimezone(timezone.utc).isoformat(),
        "max_start_time": end.astimezone(timezone.utc).isoformat(),
        "selects": SELECTS, "page_size": 50, "include_subtree_usage": True,
    }
    if trace_id is not None:
        body["trace_id"] = str(trace_id)
    else:
        body["ids"] = sorted(requested)

    endpoint, headers = upload_config()
    rows = {}
    cursors = set()
    with httpx.Client(headers=headers, transport=transport, timeout=20, follow_redirects=False) as client:
        while True:
            response = client.post(f"{endpoint}/api/v2/runs/query", json=body)
            response.raise_for_status()
            page = response.json()
            if not isinstance(page.get("items"), list):
                raise ValueError("Missing V2 items")
            for row in page["items"]:
                uid = str(UUID(row["id"]))
                if (uid in rows or row["project_id"] != str(project_id)
                        or (trace_id and row["trace_id"] != str(trace_id))
                        or (requested and uid not in requested)):
                    raise ValueError("Unexpected or duplicate run")
                # Ancestors are ordered from the root down to the direct parent.
                parents = row.get("parent_run_ids")
                if parents is None:
                    parents = []
                if not isinstance(parents, list):
                    raise ValueError("Invalid ancestor list")
                status = row["status"].lower()
                if status not in {"success", "error", "pending"}:
                    raise ValueError("Invalid run status")
                rows[uid] = {
                    "trace_id": row["trace_id"], "parent_run_id": parents[-1] if parents else None,
                    "name": row["name"], "status": status,
                    "thread_id": row.get("thread_id"),
                    **{key: row.get(key) for key in TOKEN_FIELDS},
                }
            cursor = page.get("next_cursor")
            if not cursor:
                return rows
            if not isinstance(cursor, str) or cursor in cursors:
                raise ValueError("Invalid or repeated cursor")
            cursors.add(cursor)
            body["cursor"] = cursor


def load_reports(paths: list[Path]) -> tuple[UUID, dict]:
    """Accept the two B-stage report formats. Only IDs go into the request."""
    projects = set()
    expected = {}
    for path in paths:
        report = json.loads(path.read_text(encoding="utf-8"))
        projects.add(UUID(report.get("development_session") or report["project_id"]))
        if not report["runs"]:
            raise ValueError("Empty report")
        for run in report["runs"]:
            uid = UUID(run["id"])
            if uid in expected:
                raise ValueError("Duplicate run in reports")
            fields = {
                "trace_id": run.get("trace_id") or report["root_id"],
                "name": run["name"], "parent_run_id": run["parent_run_id"],
                "status": run["status"].lower(),
            }
            if "metadata" in run:
                fields["thread_id"] = run["metadata"].get("thread_id")
            fields.update({key: run[key] for key in TOKEN_FIELDS if key in run})
            expected[uid] = fields
    if len(projects) != 1:
        raise ValueError("Reports must refer to one project")
    return projects.pop(), expected


def compare(expected: dict, rows: dict) -> dict:
    differences = Counter()
    for uid, fields in expected.items():
        actual = rows.get(str(uid))
        if actual is None:
            differences["missing"] += 1
            continue
        for key, value in fields.items():
            # V1 reported zero on non-model runs where V2 can omit usage.
            if key in TOKEN_FIELDS and value == 0 and actual[key] is None:
                continue
            if actual[key] != value:
                differences[key] += 1
    return dict(differences)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--reports", nargs="+", type=Path, help="B-stage JSON reports from one project")
    scope.add_argument("--trace-id", type=UUID, help="LangSmith trace UUID, not the local trace ID")
    parser.add_argument("--project-id", type=UUID, help="Required with --trace-id")
    parser.add_argument("--start", type=datetime.fromisoformat, required=True, help="ISO timestamp with timezone")
    parser.add_argument("--end", type=datetime.fromisoformat, required=True, help="ISO timestamp with timezone")
    args = parser.parse_args(argv)
    if bool(args.trace_id) != bool(args.project_id):
        parser.error("--trace-id and --project-id must be used together")
    try:
        if args.reports:
            project, expected = load_reports(args.reports)
            rows = query_runs(project, start=args.start, end=args.end, run_ids=list(expected))
            differences = compare(expected, rows)
        else:
            rows = query_runs(args.project_id, start=args.start, end=args.end, trace_id=args.trace_id)
            differences = {} if str(args.trace_id) in rows else {"missing_root": 1}
    except httpx.HTTPStatusError as exc:
        print(f"LangSmith query failed (HTTP {exc.response.status_code})", file=sys.stderr)
        return 2
    except (ValueError, KeyError, TypeError, AttributeError, OSError, httpx.HTTPError):
        # Do not echo API keys, response data or report contents on failure.
        print("Check the time range, report format, LangSmith configuration and V2 response.", file=sys.stderr)
        return 2
    roots = [run for uid, run in rows.items() if uid == run["trace_id"]]
    summary = {"runs": len(rows), "roots": len(roots),
               "statuses": dict(Counter(row["status"] for row in rows.values())),
               "differences": differences}
    if args.trace_id and roots:
        # The root already includes child usage. Summing all runs would double-count.
        summary["usage"] = {key: roots[0][key] for key in TOKEN_FIELDS}
    print(json.dumps(summary))
    return 1 if differences else 0


if __name__ == "__main__":
    raise SystemExit(main())
