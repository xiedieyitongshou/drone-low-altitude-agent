"""Single-pass service path with deterministic ranking and evidence fixtures."""
import json
from unittest.mock import Mock

import pytest

from app.schemas.advice import KnowledgeRetrievalRequest, RetrievedKnowledgeSnippet
from app.services import advice_retriever, llm_client, rag_bge, rag_e1_plus, rag_ef1b
from app.services.knowledge_retrievers import HybridKnowledgeRetriever


def item(key, text, **meta):
    return RetrievedKnowledgeSnippet(
        id="doc", title="索引标题", content=f"标题: 索引标题\n片段: {text}\n关键词: 不可引用",
        score=0.8, metadata={"chunk_id": key, "review_status": "approved", **meta},
    )


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("RAG_EF1B_ENABLED", "true")
    monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", "true")
    monkeypatch.setenv("RAG_LLM_EVIDENCE_ENABLED", "true")
    monkeypatch.setenv("RAG_CONFIDENCE_THRESHOLD", "0.2")
    for module, name in ((rag_e1_plus, "normalize"), (rag_e1_plus, "check_evidence"),
                         (advice_retriever, "rewrite_rag_query"), (advice_retriever, "assess_candidate_relevance")):
        monkeypatch.setattr(module, name, Mock(side_effect=AssertionError(name)))
    bge = Mock()
    monkeypatch.setattr(rag_bge, "models", lambda: bge)
    llm = Mock(return_value='{"decision":"SUFFICIENT","evidence":[{"i":0,"quote":"推迟起飞"}]}')
    monkeypatch.setattr(llm_client, "generate_text_or_raise", llm)
    return bge, llm


def test_spoken_hint_only_changes_model_input(enabled):
    bge, _ = enabled
    bge.rerank.return_value = [0.9, 0.7]
    snippets = [item("x", "正文一"), item("y", "正文二")]
    ranked = rag_ef1b.rerank_bodies("查询", snippets, matched_questions={"x": "口语问法"})
    bge.rerank.assert_called_once_with([("查询", "口语问法\n正文一"), ("查询", "正文二")])
    assert [s.content for s in ranked] == [s.content for s in snippets]
    assert all("口语问法" not in str(s.metadata) for s in ranked)
    rag_ef1b.rerank_bodies("查询", snippets)
    bge.rerank.assert_called_with([("查询", "正文一"), ("查询", "正文二")])


def test_single_fusion_original_query_and_body_only(enabled, monkeypatch):
    bge, llm = enabled
    query = "  打雷了  能飞吗？ "
    req = KnowledgeRetrievalRequest(task_type="cruise", query=query, top_k=1, risk_reasons=["预报雷暴"])
    first, second = item("x", "天气情况"), item("y", "雷暴时推迟起飞")
    bm, dense = Mock(), Mock()
    bm.retrieve.return_value = [first]
    dense.retrieve.return_value = [first, second]
    factory = Mock(return_value=HybridKnowledgeRetriever(bm25_store=bm, embedding_store=dense))
    monkeypatch.setattr(rag_ef1b, "create_retriever", factory)
    bge.rerank.return_value = [0.4, 0.9]
    result = advice_retriever.retrieve_knowledge_by_request(req)
    factory.assert_called_once_with(question_recall=True)
    assert result.retrieval_metadata["pipeline"] == "single_pass"
    assert len(result.retrieval_metadata["attempts"]) == 1
    assert bm.retrieve.call_count == dense.retrieve.call_count == 1
    assert bm.retrieve.call_args.args[0] == "打雷了 能飞吗？ 预报雷暴"
    assert dense.retrieve.call_args.args[0] == "打雷了 能飞吗？"
    bge.rerank.assert_called_once_with([("打雷了 能飞吗？", "天气情况"), ("打雷了 能飞吗？", "雷暴时推迟起飞")])
    assert json.loads(llm.call_args.kwargs["user_prompt"]) == {
        "question": query, "passages": [{"i": 0, "text": "雷暴时推迟起飞"}],
    }
    assert result.snippets[0].content == "雷暴时推迟起飞"
    assert result.snippets[0].score == 0.9
    assert result.snippets[0].metadata["chunk_id"] == "y"


@pytest.mark.parametrize("hits", [[], [item("x", "推迟起飞")]])
def test_no_second_search_or_llm_on_empty_or_low_score(enabled, hits):
    bge, llm = enabled
    retriever = Mock()
    retriever.name = "fixture"
    retriever.retrieve.return_value = hits
    bge.rerank.return_value = [0.01]
    r = advice_retriever.retrieve_knowledge_by_request(
        KnowledgeRetrievalRequest(task_type="cruise", query="打雷了"), retriever=retriever,
    )
    assert r.retrieval_status == "fallback" and not r.snippets
    assert len(r.retrieval_metadata["attempts"]) == 1
    assert retriever.retrieve.call_count == 1
    assert bge.rerank.call_count == len(hits)
    llm.assert_not_called()


def test_business_filter_and_llm_rejection(enabled):
    bge, llm = enabled
    retriever = Mock()
    retriever.name = "fixture"
    retriever.retrieve.return_value = [item("x", "不可访问", visibility="private"), item("y", "天气情况")]
    bge.rerank.side_effect = lambda pairs: [0.92] * len(pairs)
    llm.return_value = '{"decision":"INSUFFICIENT","evidence":[]}'
    r = advice_retriever.retrieve_knowledge_by_request(
        KnowledgeRetrievalRequest(task_type="cruise", query="打雷了"), retriever=retriever,
    )
    assert not r.snippets and r.retrieval_metadata["reason_code"] == "insufficient_llm_evidence"
    assert "不可访问" not in llm.call_args.kwargs["user_prompt"]


def test_enabled_by_default_with_explicit_rollback(monkeypatch):
    monkeypatch.delenv("RAG_SINGLE_PASS_ENABLED", raising=False)
    assert rag_ef1b.single_pass_enabled()
    monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", "false")
    assert not rag_ef1b.single_pass_enabled()


@pytest.mark.skipif(not rag_ef1b.enabled(), reason="requires the optional Docker BGE runtime")
def test_real_hybrid_switch_round_trip(monkeypatch):
    monkeypatch.setenv("RAG_LLM_EVIDENCE_ENABLED", "false")
    req = KnowledgeRetrievalRequest(
        task_type="cruise", query="任务排期时，如果原定执行窗口内出现雷暴或强对流风险，业务上应如何调整执行安排和起飞时段？",
    )
    for flag in (False, True, False):
        monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", str(flag))
        response = advice_retriever.retrieve_knowledge_by_request(req)
        meta = response.retrieval_metadata
        assert meta["pipeline"] == ("single_pass" if flag else "ef1b")
        assert "advice-thunderstorm-delay-001" in {s.id for s in response.snippets}
        if flag:
            assert len(meta["attempts"]) == 1 and meta["question_recall"]
            assert all("hybrid_score" in s.metadata for s in response.snippets)
