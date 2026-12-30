"""Compare the actual retrieval entry point against the frozen A/D runs."""
import json
import os
from pathlib import Path

import pytest
from sqlalchemy import text


@pytest.mark.skipif(os.getenv("PG_REPLAY") != "documents", reason="isolated Docker only")
def test_integrated(monkeypatch):
    from app.db.session import engine, SessionLocal
    from app.schemas.advice import KnowledgeRetrievalRequest
    from app.services import advice_retriever, pg_knowledge
    from scripts.import_knowledge_json import import_knowledge_json

    root = Path("/fixtures/documents")
    assert engine.url.database == "rag_index_test" and engine.url.host.startswith("rag-test-")
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT to_regclass('public.knowledge_documents')")) is None
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    import_knowledge_json()
    import_knowledge_json(root / "library.json")
    with SessionLocal.begin() as db:
        stats = pg_knowledge.rebuild(db)
        print("INDEX", stats, flush=True)
        assert stats["chunks"] == 249 and stats["questions"] == 85
    cases = [("expanded-"+c["id"], c["payload"]) for c in json.loads(Path("/cases.json").read_bytes())]
    cases += [(f"doc-{i}", dict(task_type="cruise", query=q, top_k=3))
              for i, (q, _) in enumerate(json.loads((root / "questions.json").read_bytes()))]
    rows = map(json.loads, (root / "ade/ade.jsonl").read_bytes().splitlines())
    ref = {(r["group"], r["id"]): r["local"] for r in rows}
    assert len(cases) == 150
    differences = []
    for group in ("D", "A"):
        monkeypatch.setenv("RAG_RERANK_SPOKEN_ENABLED", str(group == "D"))
        for i, (key, payload) in enumerate(cases):
            result = advice_retriever.retrieve_knowledge_by_request(KnowledgeRetrievalRequest.model_validate(payload))
            assert result.retrieval_metadata.get("retriever") == "pg_hybrid"
            hits = [s.metadata["chunk_id"] for s in result.snippets]
            if hits != ref[group, key]:
                differences.append((group, key, hits, ref[group, key]))
                print("DIFF", differences[-1], flush=True)
            if (i+1) % 25 == 0:
                print("CHECK", group, i+1, "cumulative differences", len(differences), flush=True)
    assert not differences
