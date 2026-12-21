"""Exercise the service switch and final decisions without requiring the optional model runtime."""

from types import SimpleNamespace

import pytest

from app.schemas.advice import KnowledgeRetrievalRequest, RetrievedKnowledgeSnippet
from app.services import knowledge_reranker, rag_bge
from app.services.advice_retriever import retrieve_knowledge_by_request
from app.services.rag_evidence import missing, requirements


class Retriever:
    name = "test"

    def __init__(self, *batches):
        self.batches = batches
        self.queries = []

    def retrieve(self, query, **kwargs):
        self.queries.append(query)
        return self.batches[len(self.queries) - 1]


def item(key, content, score=1, **metadata):
    return RetrievedKnowledgeSnippet(
        id=key, title="", content=content, score=score, metadata={"review_status": "approved", **metadata}
    )


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("RAG_E1_PLUS_ENABLED", "true")
    monkeypatch.setattr(knowledge_reranker, "is_llm_enabled", lambda: True)
    monkeypatch.setattr(
        knowledge_reranker, "generate_text", lambda **kw: pytest.fail("unexpected LLM review")
    )
    monkeypatch.setattr(rag_bge, "models", lambda: pytest.fail("unexpected BGE inference"))


@pytest.mark.parametrize("setting", [None, "false", "invalid"])
def test_off_preserves_existing_relevance_review(monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("RAG_E1_PLUS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("RAG_E1_PLUS_ENABLED", setting)
    monkeypatch.setattr(rag_bge, "models", lambda: pytest.fail("unexpected model load"))
    monkeypatch.setattr(knowledge_reranker, "is_llm_enabled", lambda: True)
    monkeypatch.setattr(
        knowledge_reranker,
        "generate_text",
        lambda **kw: '{"judgements":[{"id":"partial","relevant":true,"evidence":"300次"}]}',
    )
    result = retrieve_knowledge_by_request(
        KnowledgeRetrievalRequest(task_type="cruise", query="电池寿命"),
        retriever=Retriever([item("partial", "电池可充放300次后更换")]),
    )
    assert result.snippets[0].metadata["relevance_method"] == "llm"
    assert "pipeline" not in result.retrieval_metadata


def test_numeric_rejection_is_a_real_fallback_not_another_retry(enabled):
    request = KnowledgeRetrievalRequest(task_type="cruise", query="返航电量至少留百分之几？")
    candidate = item(
        "wet", "标题: 返航余量至少留百分之几？\n片段: 湿度为78%。\n知识类型: faq\n关键词: 电量30%"
    )
    source = Retriever([candidate])
    result = retrieve_knowledge_by_request(request, retriever=source)
    assert source.queries == ["返航余量至少留百分之几？"]
    assert request.query == "返航电量至少留百分之几？"
    assert not result.snippets and not result.advice
    assert result.retrieval_status == "fallback" and result.retrieval_message
    assert result.retrieval_metadata["reason_code"] == "insufficient_numeric_evidence"
    assert result.retrieval_metadata["evidence_check"]["removed"] == [
        {"chunk": "wet", "missing": "ratio/battery"}
    ]


def test_rule_results_pruned_in_order_without_backfilling(enabled):
    query = "扫描时长上限是多少小时？"
    results = [
        item(str(i), query + body)
        for i, body in enumerate(
            ("扫描时长默认值为8小时。", "扫描时长上限为十二小时。", "扫描时长上限为24小时。")
        )
    ]
    response = retrieve_knowledge_by_request(
        KnowledgeRetrievalRequest(task_type="cruise", query=query, top_k=2), retriever=Retriever(results)
    )
    assert [s.id for s in response.snippets] == ["1"]
    assert response.retrieval_metadata["evidence_check"]["decision"] == "pruned"
    assert response.retrieval_status == "success"


def test_lexical_retry_precedes_reranking_even_with_llm_enabled(enabled):
    source = Retriever([item("vague", "电池检查")], [item("good", "电池寿命")])
    response = retrieve_knowledge_by_request(
        KnowledgeRetrievalRequest(task_type="cruise", query="电池寿命"), retriever=source
    )
    assert response.retrieval_status == "rewritten_success"
    assert response.snippets[0].id == "good"
    assert "rerank_pool" not in response.retrieval_metadata


def test_filtered_siblings_do_not_override_a_successful_result(enabled):
    class MixedRetriever:
        name = "mixed"

        def retrieve(self, query, *, business_context, **kwargs):
            business_context.rejection_counts["region_mismatch"] = 1
            return [item("eligible", "电池寿命")]

    result = retrieve_knowledge_by_request(
        KnowledgeRetrievalRequest(task_type="cruise", query="电池寿命"), retriever=MixedRetriever()
    )
    assert result.retrieval_status == "success"
    assert result.retrieval_metadata["reason_code"] == "accepted"
    attempt = result.retrieval_metadata["attempts"][0]
    assert attempt["reason"] == "accepted"
    assert attempt["filter_counts"] == {"region_mismatch": 1}


def test_only_hard_filter_survivors_enter_recovery(enabled, monkeypatch):
    seen = []

    def score(pairs):
        seen.append(pairs)
        return [0.49 if "检查" in text else 0.50 for _, text in pairs]

    monkeypatch.setattr(rag_bge, "models", lambda: SimpleNamespace(rerank=score))
    first = item("first", "ZXQ734 电池检查")
    source = Retriever(
        [
            first,
            item("private", "ZXQ734", visibility="private"),
            item("weak", "ZXQ734", score=0.05),
            item("wrong", "电池检查"),
            item("other", "ZXQ734", task_type=["hover"]),
        ],
        [first, item("second", "ZXQ734 电芯循环次数")],
    )
    query = "ZXQ734 电池实际寿命有几年，在哪里查？"
    response = retrieve_knowledge_by_request(
        KnowledgeRetrievalRequest(task_type="cruise", query=query), retriever=source
    )
    assert seen == [[(query, "ZXQ734 电池检查")], [(query, "ZXQ734 电芯循环次数")]]
    assert response.retrieval_metadata["rerank_pool"] == 2
    assert [s.id for s in response.snippets] == ["second"]
    assert response.snippets[0].metadata["rerank_score"] == 0.5


def test_first_pool_wins_and_supplement_must_also_support_number(enabled, monkeypatch):
    monkeypatch.setattr(rag_bge, "models", lambda: SimpleNamespace(rerank=lambda pairs: [0.95] * len(pairs)))
    source = Retriever([item("wrong", "扫描时长上限72小时")], [item("later", "缓存2小时")])
    response = retrieve_knowledge_by_request(
        KnowledgeRetrievalRequest(task_type="cruise", query="推荐结果缓存多久？"), retriever=source
    )
    assert response.retrieval_metadata["rerank_pool"] == 1
    assert response.retrieval_metadata["reason_code"] == "insufficient_numeric_evidence"
    assert response.snippets == []


def test_switch_on_missing_models_no_mock_or_external_call(tmp_path, monkeypatch):
    monkeypatch.setenv("RAG_E1_PLUS_ENABLED", "true")
    monkeypatch.setenv("RAG_BGE_MODEL_DIR", str(tmp_path))
    response = retrieve_knowledge_by_request(KnowledgeRetrievalRequest(task_type="cruise", query="雷暴"))
    assert response.retrieval_status == "error"
    assert response.retrieval_metadata["reason_code"] == "bge_unavailable"
    assert not response.snippets


def test_snapshots_refresh_documents_but_never_reuse_query_vectors(tmp_path):
    model = rag_bge.LocalBge.__new__(rag_bge.LocalBge)
    model._snapshot_dir = None
    seen = []

    def encode(texts):
        seen.extend(texts)
        return [[1.0]]

    model._encode = encode
    chunk = SimpleNamespace(metadata={}, content="雷暴", title="天气")
    old = model.documents(tmp_path / "a", [chunk])
    assert model.documents(tmp_path / "a", [chunk]) is old
    assert model.documents(tmp_path / "b", [chunk]) is not old
    model.embed_texts(["雷暴"])
    model.embed_texts(["雷暴"])
    assert seen == ["天气\n雷暴\n"] * 2 + [rag_bge.QUERY_PREFIX + "雷暴"] * 2


@pytest.mark.parametrize(
    "question,body,ok",
    [
        ("数量默认取几，最大能配到几？", "请保留Top-K备选地点。", False),
        ("数量默认取几，最大能配到几？", "默认取三，最大为十。", True),
        ("小时雨量达到多少毫米？", "雨量为零点二五毫米。", True),
        ("重试间隔是多少分钟？", "扫描时长10分钟，重试间隔另定。", False),
        ("缓存时长是多少小时？", "缓存时长为半小时。", True),
        ("返航航速上限是多少公里每小时？", "风速上限每小时二十公里。", False),
        ("返航电量至少留百分之几？", "湿度上限为80%，电量预留百分之三十。", True),
    ],
)
def test_metric_binding(question, body, ok):
    needs = requirements(question)
    assert needs
    assert (missing(body, needs) is None) == ok
