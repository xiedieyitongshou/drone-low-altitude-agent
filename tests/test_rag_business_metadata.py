import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.schemas.advice import (
    KnowledgeBusinessContext, KnowledgeRetrievalRequest, RetrievedKnowledgeSnippet,
)
from app.schemas.assessment import CruiseAssessmentResponse, CruiseHistoryResponse
from app.schemas.comparison import MultiLocationComparisonResponse
from app.schemas.knowledge import KnowledgeDocumentUpdate
from app.schemas.recommendation import RecommendationResponse
from app.services import response_composer as composer
from app.services.advice_retriever import retrieve_knowledge_by_request
from app.services.comparison import location_comparison
from app.services.rag_context_mapper import build_knowledge_request_from_rule_context
from app.services.vector_knowledge_store import document_rejection_reasons


SEED = Path("data/knowledge/advice_rules.json")
RECOMMEND = "advice-recommend-window-001"
COMPARE = "advice-compare-topk-002"
GUANGZHOU = "policy-guangzhou-controlled-airspace-001"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_SOURCE_PATH", str(SEED))
    monkeypatch.setenv("KNOWLEDGE_RETRIEVER", "bm25")
    monkeypatch.setenv("LLM_ENABLED", "false")


def _assessment(name="东丽区", province="天津市", city="天津市"):
    return CruiseAssessmentResponse(
        request={"location": name, "date": "2026-12-16", "task_type": "cruise",
                 "start_time": "10:00", "end_time": "11:00"},
        weather={"location": {"name": name, "location_id": "test", "adm1": province, "adm2": city,
                              "latitude": "0", "longitude": "0"}, "hourly_weather": []},
        warnings={"warnings": [{"event_type": "大风", "warning_level": "蓝色"}]},
        advice={"allow_cruise": False, "overall_decision": "禁飞",
                "summary_risk_factors": ["2026-12-16T10:00+08:00 风险较高：风速偏高；风力等级过高"]},
    )


@pytest.mark.parametrize("location", [
    ("东丽区", "天津市", "天津市"), ("黄华市", None, None), ("黄骅市", "河北省", "沧州市"),
    ("天河区", "广东省", "广州市"),
])
def test_weather_evaluation_does_not_show_policies_even_for_matching_city(location):
    result = composer.compose_evaluation_response(_assessment(*location))
    assert result.overall_decision == "禁飞"
    assert result.details["knowledge_snippets"] == []
    assert result.details["advice"] == []


@pytest.mark.parametrize("city,allowed", [("广州市", True), ("天津", False), (None, False)])
def test_explicit_policy_question_respects_city(city, allowed):
    response = retrieve_knowledge_by_request(KnowledgeRetrievalRequest(
        task_type="cruise", query="管控区域政策", city=city,
    ))
    assert (GUANGZHOU in {item.id for item in response.snippets}) == allowed


def test_legacy_rule_request_defaults_to_evaluation_and_preserves_relevant_results():
    response = retrieve_knowledge_by_request(KnowledgeRetrievalRequest(
        task_type="cruise", overall_decision="慎飞", risk_reasons=["风速中等偏高", "管控区域"],
        warning_types=[], warning_levels=[], city="广州",
    ))
    for items in (response.advice, response.snippets):
        assert {item.id for item in items} == {"advice-high-wind-reduce-risk-001"}


@pytest.mark.parametrize("retriever", ["bm25", "tfidf", "embedding", "hybrid"])
def test_filters_apply_to_advice_and_chunks_before_top_k(retriever, monkeypatch, tmp_path):
    monkeypatch.setenv("KNOWLEDGE_RETRIEVER", retriever)
    # All distractors have identical text. Only structured metadata distinguishes them.
    base = dict(title="大风巡航", advice_text="大风巡航处置", category="risk_advice",
                task_type=["cruise"], priority="medium", knowledge_type="risk_advice",
                city="天津", applicable_scenes=["evaluate"], review_status="approved")
    documents = [
        dict(base, id="a", city="广州"), dict(base, id="b", applicable_scenes=["compare"]),
        dict(base, id="c", knowledge_type="policy_hint"), dict(base, id="d", knowledge_type="faq"),
        dict(base, id="e", task_type=["survey"]), dict(base, id="f", expires_at="2026-12-15"),
        dict(base, id="g", effective_at="2026-12-17"), dict(base, id="valid", region="东丽"),
    ]
    path = tmp_path / "library.json"
    path.write_text(json.dumps({"version": "test", "items": documents}), encoding="utf-8")
    monkeypatch.setenv("KNOWLEDGE_SOURCE_PATH", str(path))
    request = build_knowledge_request_from_rule_context(
        task_type="cruise", overall_decision="慎飞", risk_reasons=["大风巡航"],
        location=_assessment().weather.location, as_of=date(2026, 12, 16), top_k=1,
    )
    response = retrieve_knowledge_by_request(request)
    assert [item.id for item in response.advice] == ["valid"]
    assert [item.id for item in response.snippets] == ["valid"]
    assert response.snippets[0].metadata["applicable_scenes"] == ["evaluate"]
    counts = response.retrieval_metadata["attempts"][0]["filter_counts"]
    assert {"scene_mismatch", "knowledge_type_mismatch", "task_type_mismatch",
            "region_mismatch", "expired", "not_yet_effective"} <= counts.keys()


@pytest.mark.parametrize("scene,expected", [
    ("evaluate", set()), ("history", set()), ("recommend", {RECOMMEND}), ("compare", {COMPARE}),
])
def test_scene_specific_sops_in_both_outputs(scene, expected):
    result = retrieve_knowledge_by_request(build_knowledge_request_from_rule_context(
        scene=scene, task_type="cruise", overall_decision="适飞", risk_reasons=["推荐窗口 多地点排序"],
    ))
    assert {item.id for item in result.advice} == expected
    assert {item.id for item in result.snippets} == expected


def test_recheck_rejects_cross_scene_result_from_old_index_on_both_attempts():
    retriever = Mock()
    retriever.name = "legacy"
    retriever.retrieve.return_value = [RetrievedKnowledgeSnippet(
        id=COMPARE, score=30, title="多地点排序", content="排序",
        metadata={"review_status": "approved", "knowledge_type": "sop"},
    )]
    result = retrieve_knowledge_by_request(
        KnowledgeRetrievalRequest(scene="evaluate", task_type="cruise", overall_decision="适飞"),
        retriever=retriever,
    )
    assert result.snippets == [] and retriever.retrieve.call_count == 2
    for attempt in result.retrieval_metadata["attempts"]:
        assert attempt["rejected_candidates"] == [{"id": COMPARE, "reasons": ["scene_mismatch"]}]


@pytest.mark.parametrize("level,expected", [("蓝色", False), ("orange", True)])
def test_warning_level_cannot_come_from_another_event(level, expected):
    request = build_knowledge_request_from_rule_context(
        task_type="cruise", overall_decision="禁飞", risk_reasons=["预警"],
        warning_items=[{"event_type": "大风", "warning_level": level},
                       {"event_type": "大雾", "warning_level": "橙色"}],
    )
    result = retrieve_knowledge_by_request(request)
    for items in (result.advice, result.snippets):
        assert ("advice-warning-orange-cancel-002" in {item.id for item in items}) == expected


def test_location_scope_must_respect_parent_and_district():
    context = KnowledgeBusinessContext(region="东丽区", province="天津市", city="天津市")
    for fields in ({"province": "天津"}, {"region": "全国"}, {}, {"city": "天津", "region": "东丽"}):
        assert not document_rejection_reasons({"review_status": "approved", **fields}, context)
    for fields in ({"province": "广东"}, {"city": "广州", "region": "东丽"},
                   {"region": "南开区", "city": "天津"}, {"city": "天津", "province": "河北"}):
        assert "region_mismatch" in document_rejection_reasons({"review_status": "approved", **fields}, context)
    assert "region_mismatch" in document_rejection_reasons(
        {"review_status": "approved", "city": "朝阳市"}, KnowledgeBusinessContext(region="朝阳区")
    )


def test_composers_use_selected_location_date_and_warnings(monkeypatch):
    captured = []

    def capture(payload):
        captured.append(payload)
        return retrieve_knowledge_by_request(payload)

    monkeypatch.setattr(composer, "retrieve_knowledge_by_request", capture)
    assessment = _assessment()
    composer.compose_evaluation_response(assessment)
    composer.compose_history_response(CruiseHistoryResponse(
        request_id="history", created_at="2026-12-20", **assessment.model_dump(),
    ))
    monkeypatch.setattr(location_comparison, "evaluate_cruise_request", lambda request: assessment)
    selected = location_comparison._evaluate_single_location(
        "东丽区", "2026-12-16", "10:00", "11:00", "cruise", None,
    )
    composer.compose_comparison_response(MultiLocationComparisonResponse(
        request=assessment.request, recommended_location=selected, comparisons=[selected],
    ))
    composer.compose_recommendation_response(RecommendationResponse(
        request=assessment.request, weather=assessment.weather, warnings=assessment.warnings,
        recommendation={"strategy": {"min_window_hours": 1}, "recommended_windows": [{
            "rank": 1, "start_time": "2026-12-17T10:00+08:00", "end_time": "2026-12-17T11:00+08:00",
            "duration_hours": 1, "risk_score": 0, "overall_decision": "适飞",
        }]},
    ))
    assert [item.scene for item in captured] == ["evaluate", "history", "compare", "recommend"]
    assert [item.as_of.day for item in captured] == [16, 16, 16, 17]
    for item in captured:
        assert (item.region, item.city, item.province) == ("东丽区", "天津市", "天津市")
        assert item.warning_pairs == [("大风", "蓝色")]


def test_invalid_admin_scene_rejected_at_edit_time():
    with pytest.raises(ValidationError):
        KnowledgeDocumentUpdate(metadata={"applicable_scenes": ["typo"]})


def test_alternative_window_never_inherits_the_primary_location(monkeypatch):
    alternative = _assessment("天河区", "广东省", "广州市")
    result = RecommendationResponse(
        request=alternative.request, weather=alternative.weather, warnings=alternative.warnings,
        recommendation={"strategy": {"min_window_hours": 1}, "recommended_windows": [{
            "rank": 1, "start_time": "2026-12-16T10:00+08:00", "end_time": "2026-12-16T11:00+08:00",
            "location": "天河区", "source_stage": "alternative", "duration_hours": 1,
            "risk_score": 0, "overall_decision": "适飞",
        }]},
    )
    combined = RecommendationResponse(
        request=_assessment().request, recommendation=result.recommendation,
        location_results=[{"location": "天河区", "result": result.model_dump(mode="json")}],
    )
    capture = Mock(wraps=retrieve_knowledge_by_request)
    monkeypatch.setattr(composer, "retrieve_knowledge_by_request", capture)
    composer.compose_recommendation_response(combined)
    request = capture.call_args.kwargs["payload"]
    assert (request.region, request.city, request.province) == ("天河区", "广州市", "广东省")
    assert request.warning_pairs == [("大风", "蓝色")]
