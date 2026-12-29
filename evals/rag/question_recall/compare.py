"""Paired Docker eval. Run each suite in a fresh container with empty /app/data."""
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

from app.schemas.advice import KnowledgeRetrievalRequest
from app.services import rag_ef1b
from app.services.advice_retriever import retrieve_knowledge_by_request
from app.services.knowledge_retrievers import HybridKnowledgeRetriever
from app.services.rag_evidence import passage_body

ROOT = Path("evals/rag")


def read(path):
    return json.loads(Path(path).read_bytes())


def ids(items):
    keys = [s.metadata["chunk_id"] for s in items]
    assert len(keys) == len(set(keys))
    return keys


def observe(method, name, ranks):
    def wrapped(*args, **kwargs):
        items = method(*args, **kwargs)
        ranks.setdefault(name, ids(items))
        return items
    return wrapped


def retrieve(case, on, single_pass=False, saved=None):
    os.environ["RAG_QUESTION_RECALL_ENABLED"] = str(on and not single_pass)
    os.environ["RAG_SINGLE_PASS_ENABLED"] = str(on and single_pass)
    request = KnowledgeRetrievalRequest.model_validate(case["payload"])
    store = rag_ef1b._MergedEmbedding
    ranks = {}
    with patch.object(store, "retrieve", observe(store.retrieve, "vector", ranks)), \
         patch.object(HybridKnowledgeRetriever, "retrieve", observe(HybridKnowledgeRetriever.retrieve, "hybrid", ranks)):
        start = time.perf_counter()
        result = retrieve_knowledge_by_request(request)
        ms = round((time.perf_counter() - start) * 1000, 2)
    meta = result.retrieval_metadata
    pipeline = "single_pass" if single_pass and on else "ef1b"
    assert result.retrieval_status != "error" and meta["pipeline"] == pipeline, (case["id"], meta.get("reason_code"))
    assert bool(meta.get("question_recall")) == on
    items = result.snippets
    if on:
        assert all(s.content and s.content == passage_body(s.content).strip() for s in items)
    payload = [case["payload"]["query"], [(s.metadata["chunk_id"], passage_body(s.content).strip()) for s in items]]
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
    if saved and on and items:
        print(json.dumps([case["id"], payload]), file=saved, flush=True)
    return dict(id=case["id"], on=on, **ranks, local=ids(items), local_ms=ms, review_input=digest,
                attempts=len(meta["attempts"]), expanded=bool(meta.get("bm25_expanded")))


def main(suite, single_pass=False):
    assert suite in ("original", "numeric")
    os.environ["LLM_ENABLED"] = "false"
    os.environ.update(RAG_EF1B_ENABLED="true", RAG_LLM_EVIDENCE_ENABLED="false", LANGSMITH_TRACING="false")
    library = read("/published.json")
    if suite == "numeric":
        library["items"].extend(read(ROOT / "retrieval_experiments/rag-e1-20261220/extra-docs.json"))
    target = Path("data/knowledge/advice_rules.json")
    target.parent.mkdir(parents=True, exist_ok=False)
    target.write_text(json.dumps(library, ensure_ascii=False), encoding="utf8")
    assert sum(map(len, rag_ef1b._view(target)[2].values())) == 85
    cases = [c for c in read(ROOT / "llm_review/frozen.json") if c["suite"] == suite]
    for on in (False, True):
        retrieve(cases[0], on, single_pass)
    # Alternate order to balance effects of warming shared model caches.
    with Path("/out", suite + ".jsonl").open("x") as out, \
         Path("/out", suite + ".inputs").open("x") if single_pass else open(os.devnull, "w") as saved:
        for n, case in enumerate(cases):
            for on in (bool(n % 2), not bool(n % 2)):
                print(json.dumps(retrieve(case, on, single_pass, saved)), file=out, flush=True)
            if n % 20 == 0:
                print(suite, n + 1, flush=True)


if __name__ == "__main__":
    main(sys.argv[1], "--single-pass" in sys.argv)
