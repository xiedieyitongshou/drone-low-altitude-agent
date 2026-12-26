"""Run within isolated Docker /tmp using the same fixtures as rag_e1_plus_regression."""
import json
import sys
import time
from pathlib import Path

from rag_e1_plus_regression import setup, digest
from app.services import advice_retriever, rag_ef1b, rag_e1_plus

def compare(rows, reference):
    for row in rows:
        expected = reference[row["id"]]
        for field in ("status", "reason", "returned", "route"):
            assert row[field] == expected[field], (row["id"], field, row[field], expected[field])
        for score, baseline in zip(row["scores"], expected["scores"], strict=True):
            if baseline is None:
                assert score is None
            else:
                assert score is not None and abs(score - baseline) < 1e-6, (row["id"], score, baseline)


suite = sys.argv[1]
assert suite in ("original", "numeric")
assert Path.cwd() == Path("/tmp") and rag_ef1b.enabled() and not rag_e1_plus.enabled()
meta, cases, _, requests, snap = setup(suite)
for folder, key in [("embedding", "files"), ("reranker", "reranker_files")]:
    for name, value in meta[key].items():
        assert digest(Path("/models") / folder / name) == value
chunks, _, questions = rag_ef1b._view(snap.source)
assert len(chunks) == meta["documents"]
assert {k: v for k, v in questions.items() if v} == json.loads(Path("/questions.json").read_bytes())
assert digest(Path("/questions.json")) == "26c935bcd8dc1eee7ec0e0bc8e2ca79daa3cbacb698ec92fc412fbd07bf38210"
control = Path("data/knowledge/index/current.json")
before = digest(control)
print(suite, len(cases), len(chunks), "chunks, 85 questions", flush=True)
for key in (["NA4", "SZ1"] if suite == "original" else ["NP01", "NN02"]):
    advice_retriever.retrieve_knowledge_by_request(requests[key])
with Path("/out", suite + ".jsonl").open("x") as f:
    for i, case in enumerate(cases, 1):
        key = case["id"]
        start = time.perf_counter()
        r = advice_retriever.retrieve_knowledge_by_request(requests[key])
        ms = (time.perf_counter() - start) * 1000
        m = r.retrieval_metadata
        assert m["pipeline"] == "ef1b" and m["retriever"] == "hybrid" and m["index_version"] == snap.version, m
        assert r.retrieval_status in ("success", "rewritten_success", "fallback"), (key, m)
        assert all(a["llm_review_status"] in ("disabled", "not_needed") for a in m["attempts"])
        row = dict(id=key, query=case["payload"].get("query"), expected=case["expected"],
                   gold=case.get("evidence", []), status=r.retrieval_status, reason=m.get("reason_code"),
                   returned=[s.metadata["chunk_id"] for s in r.snippets],
                   route=[s.metadata.get("relevance_method") for s in r.snippets],
                   scores=[s.metadata.get("rerank_score") for s in r.snippets], ms=round(ms, 4))
        print(json.dumps(row, ensure_ascii=False), file=f, flush=True)
        if i % 20 == 0:
            print(suite, i)
assert digest(control) == before
rows = list(map(json.loads, Path("/out", suite + ".jsonl").read_bytes().splitlines()))
assert len(rows) == len(cases) == len({row["id"] for row in rows})
compare(rows, json.loads(Path("/ef1b_reference.json").read_bytes()))
print("DONE", suite)
