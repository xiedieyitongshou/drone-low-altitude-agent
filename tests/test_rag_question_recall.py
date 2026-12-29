"""Question vectors are alternate keys for a chunk, never answer material."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.schemas.advice import KnowledgeRetrievalRequest
from app.services import llm_client, rag_ef1b
from app.services.advice_retriever import retrieve_knowledge_by_request
from app.services.knowledge_chunker import IndexedKnowledgeChunk
from app.services.knowledge_retrievers import HybridKnowledgeRetriever


def chunk(key, **metadata):
    doc, index = key.split("::chunk-")
    return IndexedKnowledgeChunk(
        id=key, knowledge_id=doc, chunk_type="faq", chunk_index=int(index) - 1, title=doc,
        content="标题: 标题\n片段: 电池寿命取决于使用环境。\n关键词: 标签", source=None, source_url=None,
        metadata={"chunk_id": key, "review_status": "approved", **metadata},
    )


@pytest.fixture
def store(monkeypatch, tmp_path):
    chunks = [chunk("a::chunk-1"), chunk("a::chunk-2"), chunk("b::chunk-1"),
              chunk("private::chunk-1", visibility="private"), chunk("draft::chunk-1", review_status="draft")]
    allowed = {"a::chunk-1": ["电池能撑多久", "电池能撑多久", "能用几年"],
               "private::chunk-1": ["私有问法"], "draft::chunk-1": ["未审核问法"]}
    provider = Mock(model="fixture", dimension=2)
    provider.name = "fixture"
    provider.embed_texts.return_value = [[1, 0]]
    provider.documents.return_value = [[0.1, 0], [0.8, 0], [0.7, 0], [1, 0], [1, 0]]
    provider.question_vectors.side_effect = lambda qs: [[0.95 if q == "能用几年" else 0.9, 0] for q in qs]
    s = rag_ef1b._MergedEmbedding(provider=provider, index_dir=tmp_path, min_score=0)
    s._snapshot = SimpleNamespace(source=tmp_path / "source", directory=tmp_path, root=tmp_path, version="v1")
    monkeypatch.setattr(s, "_ensure_index", lambda: None)
    monkeypatch.setattr(rag_ef1b, "_view", lambda source: (chunks, None, allowed))
    return s


@pytest.mark.parametrize("value", [None, "false", "0", "invalid"])
def test_default_off(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("RAG_QUESTION_RECALL_ENABLED", raising=False)
    else:
        monkeypatch.setenv("RAG_QUESTION_RECALL_ENABLED", value)
    assert not rag_ef1b.question_recall_enabled()


def test_max_before_top_k_and_merge_by_chunk_id(store):
    assert store.retrieve("电池", top_k=1)[0].metadata["chunk_id"] == "a::chunk-2"
    store.provider.question_vectors.assert_not_called()
    store.question_recall = True
    result = store.retrieve("电池", top_k=2)
    assert [s.metadata["chunk_id"] for s in result] == ["a::chunk-1", "a::chunk-2"]
    # Existing per-chunk business boost is applied once, after max pooling.
    factor = 1 + result[0].metadata["rerank_boost"] * 0.05
    assert [s.score for s in result] == pytest.approx([0.95 * factor, 0.8 * factor])
    assert "能用几年" not in str(result)
    bm25 = Mock()
    bm25.retrieve.return_value = result[:1]
    merged = HybridKnowledgeRetriever(bm25_store=bm25, embedding_store=store).retrieve("电池", top_k=5)
    assert [s.metadata["chunk_id"] for s in merged] == ["a::chunk-1", "a::chunk-2", "b::chunk-1"]
    assert merged[0].metadata["embedding_score"] == result[0].score
    assert set(merged[0].metadata["retrievers"]) == {"embedding", "bm25"}
    store.provider.question_vectors.assert_called_once()


def test_original_can_win_and_retry_uses_current_query(store):
    store.question_recall = True
    store.provider.documents.return_value[0] = [0.98, 0]
    first = store.retrieve("电池", top_k=1)[0]
    assert first.score == pytest.approx(0.98 * (1 + first.metadata["rerank_boost"] * 0.05))
    store.provider.embed_texts.return_value = [[0, 1]]
    assert store.retrieve("改写", top_k=1)[0].score == 0
    assert store.first_vector == [1, 0]


def test_answer_and_verification_only_use_body(store, monkeypatch):
    monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", "false")
    monkeypatch.setenv("RAG_EF1B_ENABLED", "true")
    monkeypatch.setenv("RAG_QUESTION_RECALL_ENABLED", "true")
    monkeypatch.setenv("RAG_LLM_EVIDENCE_ENABLED", "true")
    bm25 = Mock()
    bm25.retrieve.return_value = []

    def factory(*, question_recall):
        store.question_recall = question_recall
        return HybridKnowledgeRetriever(bm25_store=bm25, embedding_store=store)

    monkeypatch.setattr(rag_ef1b, "create_retriever", factory)
    model = Mock(return_value='{"decision":"SUFFICIENT","evidence":[{"i":0,"quote":"使用环境"}]}')
    monkeypatch.setattr(llm_client, "generate_text_or_raise", model)
    req = KnowledgeRetrievalRequest(task_type="cruise", query="电池寿命", top_k=1)
    result = retrieve_knowledge_by_request(req)
    assert result.retrieval_metadata["question_recall"]
    assert result.snippets[0].content == "电池寿命取决于使用环境。"
    assert json.loads(model.call_args.kwargs["user_prompt"]) == {
        "question": "电池寿命", "passages": [{"i": 0, "text": result.snippets[0].content}],
    }
    model.return_value = '{"decision":"SUFFICIENT","evidence":[{"i":0,"quote":"能用几年"}]}'
    refused = retrieve_knowledge_by_request(req)
    assert not refused.snippets and refused.retrieval_metadata["llm_evidence_status"] == "invalid_quote"
    monkeypatch.setenv("RAG_LLM_EVIDENCE_ENABLED", "false")
    assert retrieve_knowledge_by_request(req).snippets[0].content == "电池寿命取决于使用环境。"


@pytest.mark.skipif(not rag_ef1b.enabled(), reason="requires the optional Docker BGE runtime")
def test_real_question_recall_round_trip(monkeypatch):
    monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", "false")
    monkeypatch.setenv("RAG_LLM_EVIDENCE_ENABLED", "false")
    req = KnowledgeRetrievalRequest(task_type="cruise", query="深圳无人机作业报备政策有哪些注意事项？", city="深圳")
    for enabled in (False, True, False):
        monkeypatch.setenv("RAG_QUESTION_RECALL_ENABLED", str(enabled))
        r = retrieve_knowledge_by_request(req)
        assert r.snippets[0].id == "policy-shenzhen-airspace-check-001"
        assert bool(r.retrieval_metadata.get("question_recall")) == enabled
        assert ("片段:" in r.snippets[0].content) != enabled
