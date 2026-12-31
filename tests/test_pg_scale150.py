import os, json, time
from pathlib import Path
import pytest
from sqlalchemy import text


@pytest.mark.skipif(not os.getenv("SCALE150_N"), reason="disposable Docker only")
def test_scale150(monkeypatch):
    from app.db.session import engine, SessionLocal
    from app.schemas.advice import KnowledgeRetrievalRequest
    from app.services import advice_retriever, pg_knowledge, knowledge_retrievers as hybrid
    from scripts.import_knowledge_json import import_knowledge_json
    root = Path("/fixtures")
    assert engine.url.database == "rag_index_test" and engine.url.host.startswith("rag-test-")
    assert os.getenv("RAG_LLM_EVIDENCE_ENABLED") == "false"
    assert os.getenv("RAG_RERANK_SPOKEN_ENABLED") == "true"
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT to_regclass('public.knowledge_documents')")) is None
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    import_knowledge_json()
    import_knowledge_json(root / "documents/library.json")
    n = int(os.environ["SCALE150_N"])
    business = os.getenv("BIZ250")=="1"
    cn = os.getenv("CN250")
    if cn:
        assert cn in {"S6","S7"} and n==167 and business
        laws=root/("cn250/reduced.json" if cn=="S7" else "scale150/167.json")
        count=42 if cn=="S7" else 146
        assert import_knowledge_json(laws).created==count
        data=root/"cn250/library.json"
        size=len(json.loads(data.read_bytes())["items"])
        assert import_knowledge_json(data).created==size
        n=21+count+size
    elif n>21:
        assert import_knowledge_json(root / f"scale150/{n}.json").created == n-21
    if business and not cn:
        assert n==167
        assert import_knowledge_json(root/"business250/library.json").created==150
        n+=150
    start = time.perf_counter()
    with SessionLocal.begin() as db:
        stats = pg_knowledge.rebuild(db)
    print("INDEX",json.dumps(dict(**stats,seconds=round(time.perf_counter()-start,2))),flush=True)
    assert stats["documents"] == n
    cases = [("expanded-"+c["id"],c["payload"]) for c in json.loads(Path("/cases.json").read_bytes())]
    cases += [(f"doc-{i}",dict(task_type="cruise",query=q,top_k=3))
              for i,(q,_) in enumerate(json.loads((root/"documents/questions.json").read_bytes()))]
    assert len(cases)==150
    extra=root / "scale150/probes.json"
    if business:
        assert stats["questions"]==85
        cases += [(c["id"],dict(task_type="cruise",query=c["question"],top_k=3))
                  for c in json.loads((root/"business250/gold.json").read_bytes())]
        assert len(cases)==250
        if cn:
            import csv
            with (root/"business250/questions250.csv").open(encoding="utf-8-sig") as f:
                assert [(k,p.get("query") or "") for k,p in cases]==[(r["id"],r["question"]) for r in csv.DictReader(f)]
            if os.getenv("S7_ADAPTED") == "1":
                assert cn == "S7" and stats["chunks"] == 8081
                with (root/"cn250/adapted/labels.csv").open(encoding="utf-8-sig") as f:
                    labels = list(csv.DictReader(f))
                assert [r["old_id"] for r in labels] == [k for k,_ in cases]
                with SessionLocal.begin() as db:
                    evidence = dict(db.execute(text("SELECT chunk_id, content FROM rag_parade.rag_chunks")).all())
                for i, row in enumerate(labels):
                    keys = list(filter(None, row["cn_targets"].split("|")))
                    assert set(keys) <= evidence.keys(), (row["id"], keys)
                    if row["status"] == "replacement":
                        cases[i] = (row["id"], dict(task_type="cruise",query=row["question"],top_k=3))
                    else:
                        assert (row["id"],row["question"]) == (cases[i][0],cases[i][1].get("query") or "")
                    if keys:
                        print("GOLD", json.dumps({k:evidence[k] for k in keys}))
    elif n>21 and extra.exists():
        cases += [(c["id"],dict(task_type="cruise",query=c["query"],top_k=3))
                  for c in json.loads(extra.read_bytes()) if c["min_n"]<=n]
    def ids(items):
        return [s.metadata["chunk_id"] for s in items]
    merge = hybrid._merge_hybrid_results
    ranks = {}
    def observe(**kw):
        hits=merge(**kw)
        ranks.update(hybrid=ids(hits),vector=ids(kw["embedding_results"]),bm25=ids(kw["bm25_results"]))
        return hits
    monkeypatch.setattr(hybrid,"_merge_hybrid_results",observe)
    for key,payload in [("warmup",cases[0][1])]+cases:
        ranks.clear()
        req=KnowledgeRetrievalRequest.model_validate(payload)
        start=time.perf_counter()
        r=advice_retriever.retrieve_knowledge_by_request(req)
        ms=round(1000*(time.perf_counter()-start),2)
        assert r.retrieval_status!="error" and r.retrieval_metadata["retriever"]=="pg_hybrid"
        if key!="warmup":
            print("ROW",json.dumps(dict(id=key,local=ids(r.snippets),ms=ms,**ranks)),flush=True)
