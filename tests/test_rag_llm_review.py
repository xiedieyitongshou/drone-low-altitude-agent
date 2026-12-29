import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.schemas.advice import KnowledgeRetrievalRequest, RetrievedKnowledgeSnippet
from app.services import llm_client, rag_ef1b
from app.services.advice_retriever import retrieve_knowledge_by_request


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", "false")
    monkeypatch.setenv("RAG_EF1B_ENABLED", "true")
    monkeypatch.setenv("RAG_LLM_EVIDENCE_ENABLED", "true")
    mock = Mock(return_value='{"decision":"SUFFICIENT","evidence":[{"i":1,"quote":"检查电池"}]}')
    monkeypatch.setattr(llm_client, "generate_text_or_raise", mock)
    return mock


def retrieve(query="返航电量", bodies=("返航余量需要关注", "返航余量不足，检查电池")):
    source = Mock()
    source.name = "fixture"
    source.retrieve.return_value = [
        RetrievedKnowledgeSnippet(
            id=str(i), title="内部标题", content=f"标题: 内部标题\n片段: {body}\n关键词: 内部标签",
            score=1, metadata={"review_status": "approved"},
        )
        for i, body in enumerate(bodies)
    ]
    request = KnowledgeRetrievalRequest(task_type="cruise", query=query, top_k=2)
    return retrieve_knowledge_by_request(request, retriever=source)


@pytest.mark.parametrize("value", [None, "false", "invalid"])
def test_opt_in(model, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("RAG_LLM_EVIDENCE_ENABLED")
    else:
        monkeypatch.setenv("RAG_LLM_EVIDENCE_ENABLED", value)
    result = retrieve()
    assert len(result.snippets) == 2
    assert "llm_evidence_status" not in result.retrieval_metadata
    model.assert_not_called()


def test_only_original_query_and_selected_bodies(model):
    result = retrieve()
    assert [s.id for s in result.snippets] == ["1"]
    assert result.retrieval_metadata["llm_evidence_status"] == "sufficient"
    model.assert_called_once()
    params = model.call_args.kwargs
    assert params["system_prompt"] == Path("evals/rag/llm_review/prompt.txt").read_text(encoding="utf8").strip()
    assert json.loads(params["user_prompt"]) == {
        "question": "返航电量",
        "passages": [{"i": 0, "text": "返航余量需要关注"}, {"i": 1, "text": "返航余量不足，检查电池"}],
    }


@pytest.mark.parametrize("decision", ["INSUFFICIENT", "UNCERTAIN"])
def test_refusal(model, decision):
    model.return_value = json.dumps({"decision": decision, "evidence": [], "missing": "缺依据"})
    result = retrieve()
    assert result.retrieval_status == "fallback" and not result.snippets
    assert result.retrieval_metadata["reason_code"] == "insufficient_llm_evidence"
    model.assert_called_once()


@pytest.mark.parametrize("evidence", [
    [], [{"i": True, "quote": "检查电池"}], [{"i": -1, "quote": "检查电池"}],
    [{"i": 2, "quote": "检查电池"}], [{"i": 0, "quote": "检查电池"}],
    [{"i": 1, "quote": "检查电池"}, {"i": 0, "quote": "内部标签"}],
])
def test_invalid_citations_never_pass(model, evidence):
    model.return_value = json.dumps({"decision": "SUFFICIENT", "evidence": evidence})
    result = retrieve()
    assert not result.snippets and result.retrieval_status == "error"
    assert result.retrieval_metadata["reason_code"] == "llm_evidence_error"


def test_service_failure_and_invalid_response(model):
    model.side_effect = [llm_client.LLMClientError("disabled"), "not JSON"]
    for verdict in ("unavailable", "invalid_response"):
        result = retrieve()
        assert not result.snippets and result.retrieval_status == "error"
        assert result.retrieval_metadata["llm_evidence_status"] == verdict


def test_skip_before_review(model):
    assert not retrieve(bodies=()).snippets
    assert not retrieve("返航电量至少留百分之几？", ("返航余量至少留百分之几？湿度为78%。",)).snippets
    retrieve(None)
    model.assert_not_called()


@pytest.mark.skipif(not rag_ef1b.enabled(), reason="requires the optional Docker BGE runtime")
def test_real_hybrid_results_reach_final_review(model, monkeypatch):
    request = KnowledgeRetrievalRequest(
        task_type="cruise", query="深圳无人机作业报备政策有哪些注意事项？", city="深圳",
    )
    monkeypatch.setenv("RAG_LLM_EVIDENCE_ENABLED", "false")
    baseline = retrieve_knowledge_by_request(request)
    assert baseline.snippets[0].id == "policy-shenzhen-airspace-check-001"
    model.assert_not_called()
    monkeypatch.setenv("RAG_LLM_EVIDENCE_ENABLED", "true")
    model.return_value = '{"decision":"INSUFFICIENT","evidence":[]}'
    reviewed = retrieve_knowledge_by_request(request)
    assert reviewed.retrieval_status == "fallback" and not reviewed.snippets
    model.assert_called_once()
    assert json.loads(model.call_args.kwargs["user_prompt"])["question"] == request.query
