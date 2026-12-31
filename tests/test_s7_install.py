"""Check the production seed against the frozen evaluation, without loading BGE."""
import csv

from app.schemas.advice import KnowledgeAdviceLibrary
from app.services import pg_knowledge, rag_ef1b
from scripts.s7_install import ROOT, documents


def test_s7_sources_and_targets(monkeypatch):
    monkeypatch.setenv("RAG_POLICY_ARTICLES_V2", "1")
    docs = documents()
    items = [pg_knowledge._advice_item(row) for row in docs.values()]
    lib = KnowledgeAdviceLibrary(version="S7", items=items)
    chunks = pg_knowledge.build_indexed_chunks(lib, merge_sop_notes=True)
    keys = {c.id for c in chunks}
    assert len(docs) == 219
    assert len(keys) == len(chunks) == 8081
    assert sum(len(item.spoken_questions or rag_ef1b.matching_questions(item)) for item in items) == 85
    with (ROOT/"evals/rag/cn250/adapted/labels.csv").open(encoding="utf-8-sig") as f:
        labels = list(csv.DictReader(f))
    assert len(labels) == 250
    assert sum(bool(r["cn_targets"]) for r in labels) == 189
    for r in labels:
        assert set(filter(None,r["cn_targets"].split("|"))) <= keys
