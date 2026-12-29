import json
from pathlib import Path

import pytest

from app.schemas.advice import KnowledgeAdviceLibrary, KnowledgeRetrievalRequest
from app.services import rag_ef1b
from app.services.advice_retriever import retrieve_knowledge_by_request
from app.services.knowledge_chunker import build_indexed_chunks


@pytest.mark.parametrize("value", ["", "false", "invalid", "0"])
def test_ef1b_opt_in(monkeypatch, value):
    monkeypatch.setenv("RAG_EF1B_ENABLED", value)
    assert not rag_ef1b.enabled()


def test_notes_and_question_versioning():
    source = Path("data/knowledge/advice_rules.json")
    library = KnowledgeAdviceLibrary.model_validate_json(source.read_bytes())
    original = build_indexed_chunks(library)
    merged, index, questions = rag_ef1b._view(source)
    assert len(original) == 24 and len(merged) == len(index.doc_tokens) == 17
    assert questions == json.loads(Path("evals/rag/multi_query/questions.json").read_bytes())
    sop = next(i for i in library.items if i.knowledge_type.value == "sop")
    assert sop.notes in next(c.content for c in merged if c.knowledge_id == sop.id)
    assert not rag_ef1b.matching_questions(sop.model_copy(update={"notes": "更新说明"}))
    assert not rag_ef1b.matching_questions(sop.model_copy(update={"id": "new"}))
    sop.advice_text = "步骤1：准备\n步骤2：检查"
    assert len(build_indexed_chunks(library, merge_sop_notes=True)) > len(merged)


def test_missing_models_do_not_silently_switch_to_llm(monkeypatch, tmp_path):
    monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", "false")
    monkeypatch.setenv("RAG_EF1B_ENABLED", "true")
    monkeypatch.setenv("RAG_BGE_MODEL_DIR", str(tmp_path))
    r = retrieve_knowledge_by_request(KnowledgeRetrievalRequest(task_type="cruise", query="电池寿命"))
    assert r.retrieval_status == "error"
    assert r.retrieval_metadata["pipeline"] == "ef1b"
    assert r.retrieval_metadata["reason_code"] == "bge_unavailable"


@pytest.mark.skipif(not rag_ef1b.enabled(), reason="requires the optional Docker BGE runtime")
def test_real_bge_switch_roundtrip(monkeypatch):
    monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", "false")
    req = KnowledgeRetrievalRequest(task_type="cruise", query="深圳无人机作业报备政策有哪些注意事项？", city="深圳")
    for new, old, pipeline in [(1, 0, "ef1b"), (1, 1, "ef1b"), (0, 1, "e1_plus"), (0, 0, None), (1, 0, "ef1b")]:
        monkeypatch.setenv("RAG_EF1B_ENABLED", str(new))
        monkeypatch.setenv("RAG_E1_PLUS_ENABLED", str(old))
        result = retrieve_knowledge_by_request(req)
        assert result.retrieval_metadata.get("pipeline") == pipeline
        assert result.retrieval_metadata["retriever"] == ("hybrid" if pipeline else "bm25")
        assert result.snippets[0].id == "policy-shenzhen-airspace-check-001"
