"""Paid retrieval-to-review benchmark on a disposable PostgreSQL instance."""
import csv
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

import httpx
from sqlalchemy import text

from app.db.session import engine, SessionLocal
from app.schemas.advice import KnowledgeRetrievalRequest
from app.services import advice_retriever, llm_client, pg_knowledge, rag_bge, rag_ef1b, rag_llm_review
from app.services.embedding_providers import cosine_similarity
from app.services.rag_fallback import load_rag_confidence_threshold
from scripts.import_knowledge_json import import_knowledge_json

ROOT = Path("/fixtures")
DOCS = ROOT / "documents"
LOG = Path("/out/ade.jsonl")
state = threading.local()
local_slot = threading.Lock()
write_lock = threading.Lock()


def ids(items):
    return [s.metadata["chunk_id"] for s in items]


def read(path):
    return json.loads(path.read_bytes())


def main():
    import os
    assert sys.argv[1:] in (["--paid"], ["--paid", "--retry-errors"], ["--paid", "--integrated"])
    integrated = "--integrated" in sys.argv
    log = LOG.with_name("ad.jsonl") if integrated else LOG
    retry = "--retry-errors" in sys.argv
    output = log.with_name("retry.jsonl") if retry else log
    assert engine.url.database == "rag_index_test" and engine.url.host.startswith("rag-test-")
    cfg = llm_client.load_llm_config()
    assert cfg.enabled and cfg.api_key and cfg.provider == "deepseek" and cfg.model == "deepseek-v4-flash"
    assert rag_llm_review.enabled() and pg_knowledge.enabled(None) and load_rag_confidence_threshold() == 0.2
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT to_regclass('public.knowledge_documents')")) is None
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    import_knowledge_json()
    import_knowledge_json(DOCS / "library.json")
    vectors = {}
    with SessionLocal.begin() as db:
        stats = pg_knowledge.rebuild(db)
        print("INDEX", stats, flush=True)
        assert stats["chunks"] == 249 and stats["questions"] == 85
        assert db.scalar(text("SELECT count(*) FROM knowledge_documents WHERE visibility='public'")) == 21
        for k,q,v in db.execute(text("SELECT chunk_id,question,embedding::text FROM rag_parade.rag_questions")):
            vectors.setdefault(k, []).append((q, json.loads(v)))
    cases = [("expanded-"+c["id"], c["payload"]) for c in read(ROOT/"retrieval_experiments/rag-bcde-20261220/frozen.json")]
    cases += [(f"doc-{i}",dict(task_type="cruise",query=q,top_k=3)) for i,(q,_) in enumerate(read(DOCS/"questions.json"))]
    with (DOCS/"rank.csv").open(encoding="utf-8-sig") as f:
        reference = {r["id"]: r for r in csv.DictReader(f)}
    assert len(cases) == len(reference) == 150
    model = rag_bge.models()
    rerank = rag_ef1b.rerank_bodies
    score = model.rerank
    embed = model.embed_texts
    review = rag_llm_review.review
    send = httpx.Client.send

    def remember(texts):
        result = embed(texts)
        state.vec = result[0]
        return result

    def rank(query, snippets):
        state.record["hybrid"] = ids(snippets)
        state.snippets = snippets
        return rerank(query, snippets)

    def augment(pairs):
        if state.group == "A":
            return score(pairs)
        enriched = []
        for s,(q,body) in zip(state.snippets,pairs,strict=True):
            prefix = [s.title] if state.group == "E" else []
            options = vectors.get(s.metadata["chunk_id"])
            if options:
                prefix.append(max((cosine_similarity(state.vec,v),t) for t,v in options)[1])
            enriched.append((q, "\n".join(prefix+[body])))
        return score(enriched)

    def track(client, request, **kwargs):
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        r = send(client, request, **kwargs)
        state.record["http"] = r.status_code
        if r.is_success:
            data = r.json()
            state.record.update(model=data["model"], usage=data["usage"])
        return r

    def measured_review(q, snippets):
        rec = state.record
        rec["local"] = ids(snippets)
        start = perf_counter()
        state.held = False
        local_slot.release()
        items, verdict = review(q,snippets)
        rec.update(verdict=verdict, review_ms=round((perf_counter()-start)*1000,2))
        return items, verdict

    if not integrated:
        model.embed_texts = remember
        model.rerank = augment
        rag_ef1b.rerank_bodies = rank
    rag_llm_review.review = measured_review
    httpx.Client.send = track
    done = set()
    if log.exists():
        first = list(map(json.loads,log.read_bytes().splitlines()))
        done = {(r["id"],r["group"]) for r in first if not retry or r["status"] != "error"}
    if retry:
        assert LOG.exists() and len(first) == 450 and not output.exists()

    def run(job):
        key, payload, group = job
        state.group = group
        rec = state.record = dict(id=key,group=group,local=[],review_ms=0,verdict="skipped")
        request = KnowledgeRetrievalRequest.model_validate(payload)
        local_slot.acquire()
        if integrated:
            # Local retrieval is serialized until the review starts.
            os.environ["RAG_RERANK_SPOKEN_ENABLED"] = str(group == "D")
        state.held = True
        start = perf_counter()
        try:
            result = advice_retriever.retrieve_knowledge_by_request(request)
            rec.update(ms=round((perf_counter()-start)*1000,2), final=ids(result.snippets),
                       status=result.retrieval_status,backend=result.retrieval_metadata.get("retriever"))
            if not request.query:
                rec["local"] = rec["final"]
            rec["reproduced"] = "|".join(rec["local"]) == reference[key][group+"_hits"]
        finally:
            if state.held:
                local_slot.release()
        with write_lock:
            with output.open("a",encoding="utf8") as f:
                print(json.dumps(rec),file=f)
            done.add((key,group))
            if len(done)%30 == 0 or rec["status"] == "error":
                print(len(done),key,group,rec["verdict"],rec.get("http"),flush=True)
        return rec

    orders = ("AD", "DA") if integrated else ("ADE","DEA","EAD","AED","EDA","DAE")
    jobs = [(key,payload,g) for i,(key,payload) in enumerate(cases)
            for g in orders[i%len(orders)] if (key,g) not in done]
    with ThreadPoolExecutor(max_workers=5) as pool:
        for rec in pool.map(run,jobs):
            if rec.get("http") in (401,403,402):
                pool.shutdown(wait=True,cancel_futures=True)
                raise RuntimeError("provider authorization or billing failed")
    assert len(done) == (300 if integrated else 450)


if __name__ == "__main__":
    main()
