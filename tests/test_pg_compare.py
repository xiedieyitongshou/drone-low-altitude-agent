"""Paired, counterbalanced benchmark of the two single-pass backends."""
import json
import os
from pathlib import Path
from time import perf_counter

import pytest
from sqlalchemy import text


@pytest.mark.skipif(os.getenv("PG_COMPARE_TEST") != "1", reason="Docker benchmark")
def test_compare(monkeypatch):
    from app.db.session import engine, SessionLocal
    from app.schemas.advice import KnowledgeRetrievalRequest
    from app.services import advice_retriever, knowledge_index_versions, pg_knowledge
    from scripts.import_knowledge_json import import_knowledge_json

    assert engine.url.database == "rag_index_test" and engine.url.host.startswith("rag-test-")
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    import_knowledge_json()
    with SessionLocal.begin() as db:
        print(pg_knowledge.rebuild(db), flush=True)
    knowledge_index_versions.ensure_default_snapshot(force=True)
    cases = json.loads(Path("/cases.json").read_bytes())
    assert len(cases) == 100

    def run(c, pg):
        monkeypatch.setenv("RAG_PG_INDEX_ENABLED", str(pg))
        request = KnowledgeRetrievalRequest.model_validate(c["payload"])
        start = perf_counter()
        r = advice_retriever.retrieve_knowledge_by_request(request)
        ms = round((perf_counter() - start)*1000, 3)
        m = r.retrieval_metadata
        assert r.retrieval_status != "error" and m["retriever"] == ("pg_hybrid" if pg else "hybrid"), (c["id"], m)
        return [ms, [s.metadata["chunk_id"] for s in r.snippets], r.retrieval_status]

    for pg in (0, 1):
        for c in cases[:2]:
            run(c, pg)
    rows = []
    for repeat in range(2):
        for i, c in enumerate(cases):
            first = (i + repeat) % 2
            pair = {k: run(c, k) for k in (first, 1-first)}
            rows.append((c, pair))
            print("PAIR", json.dumps([c["id"], repeat, pair[0], pair[1]]), flush=True)
    for k, name in enumerate(("file", "postgres")):
        times = sorted(pair[k][0] for _, pair in rows)
        top1 = top3 = rejected = unstable = 0
        for i, (case, pair) in enumerate(rows[:len(cases)]):
            hits = pair[k][1]
            unstable += hits != rows[i + len(cases)][1][k][1]
            if case["expected"] is None:
                rejected += not hits
            else:
                gold = case.get("evidence") or [case["expected"] + "::chunk-1"]
                top1 += bool(set(gold).intersection(hits[:1]))
                top3 += bool(set(gold).intersection(hits[:3]))
        print(name, dict(top1=top1, top3=top3, rejected=rejected, unstable=unstable,
                         p50_ms=times[99], p95_ms=times[189]))
