from unittest.mock import Mock

import pytest

from app.rules.cruise import apply_warning_adjustments, summarize_assessment
from app.schemas.advice import KnowledgeRetrievalRequest
from app.schemas.assessment import HourlyAssessment, RuleHit
from app.schemas.comparison import MultiLocationComparisonResponse
from app.schemas.recommendation import RecommendationResponse
from app.schemas.warning import WarningDataBundle
from app.services import advice_retriever as rag
from app.services import response_composer as composer, response_explainer
from app.services.rag_context_mapper import build_knowledge_request_from_assessment, build_knowledge_request_from_rule_context
from app.services.weather import WeatherWarningResponse, to_warning_data_bundle


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_SOURCE_PATH", "data/knowledge/advice_rules.json")
    monkeypatch.setenv("KNOWLEDGE_RETRIEVER", "bm25")
    monkeypatch.setenv("LLM_ENABLED", "false")


@pytest.mark.parametrize("text,expected", [
    ("高风险", set()),
    ("高风险预警：大雾yellow", {"low_visibility"}),
    ("高风险预警：强对流orange", {"thunderstorm"}),
    ("高风险预警：雷电yellow", {"thunderstorm"}),
    ("高风险预警：暴雨orange", {"rainfall"}),
    ("高风险预警：短时强降水orange", {"rainfall"}),
    ("局部中到大雨", {"rainfall"}),
    ("阵风较大", {"high_wind"}),
    ("高风险预警：大风red", {"high_wind"}),
    ("高风险预警：雷雨大风orange", {"rainfall", "thunderstorm", "high_wind"}),
    ("天气为雷阵雨", {"rainfall", "thunderstorm"}),
    ("风速中等偏高；湿度较高", {"high_wind", "high_humidity"}),
    ("降水量偏高；风力等级过高", {"rainfall", "high_wind"}),
    ("强风天气，能见度降低", {"high_wind", "low_visibility"}),
])
def test_text_only_risks_match_whole_weather_terms(text, expected):
    assert set(rag.infer_risk_tags([text])) == expected


@pytest.mark.parametrize("event,tag", [("大雾", "low_visibility"), ("大风", "high_wind")])
def test_structured_warning_takes_priority_over_text(monkeypatch, event, tag):
    warnings = WarningDataBundle(has_warning=True, warning_count=1, warnings=[
        {"event_type": event, "warning_level": "yellow"},
    ])
    hours = [HourlyAssessment(fx_time="2026-12-16T10:00+08:00", decision="适飞")]
    assessment = summarize_assessment(apply_warning_adjustments(hours, warnings))
    request = build_knowledge_request_from_assessment(
        task_type="cruise", assessment=assessment, warning_items=[warnings.warnings[0].model_dump()],
    )
    fallback = Mock(side_effect=AssertionError("structured warning should not use jieba"))
    monkeypatch.setattr(rag, "infer_risk_tags", fallback)
    response = rag.retrieve_knowledge_by_request(request)
    fallback.assert_not_called()
    assert set(response.context.risk_tags) == {"weather_warning", tag}
    for items in (response.advice, response.snippets):
        assert any(item.id.startswith("advice-high-wind-") for item in items) == (event == "大风")


@pytest.mark.parametrize("color,decision,advice_id", [
    ("blue", "适飞", None),
    ("yellow", "慎飞", "advice-warning-yellow-caution-001"),
    ("orange", "禁飞", "advice-warning-orange-cancel-002"),
    ("red", "禁飞", "advice-warning-orange-cancel-002"),
])
def test_weather_color_reaches_rules_and_rag_together(color, decision, advice_id):
    warnings = to_warning_data_bundle(WeatherWarningResponse.model_validate({
        "metadata": {},
        "alerts": [{"eventType": {"name": "雷电"}, "color": {"code": color}, "severity": "minor"}],
    }))
    hours = [HourlyAssessment(fx_time="2026-12-17T10:00+08:00", decision="适飞")]
    assessment = summarize_assessment(apply_warning_adjustments(hours, warnings))
    assert assessment.overall_decision == decision
    request = build_knowledge_request_from_assessment(
        task_type="cruise", assessment=assessment, warning_items=[warnings.warnings[0].model_dump()],
    )
    assert request.warning_pairs == [("雷电", color)]
    response = rag.retrieve_knowledge_by_request(request)
    assert response.context.warning_levels == [color]
    for items in (response.advice, response.snippets):
        assert {item.id for item in items if item.id.startswith("advice-warning-")} == (
            {advice_id} if advice_id else set()
        )


def test_explicit_risk_does_not_acquire_tags_from_conflicting_description(monkeypatch):
    fallback = Mock(side_effect=AssertionError("explicit tag should not use jieba"))
    monkeypatch.setattr(rag, "infer_risk_tags", fallback)
    result = rag.retrieve_knowledge_by_request(KnowledgeRetrievalRequest(
        task_type="cruise", overall_decision="慎飞", risk_tags=["low_visibility"],
        risk_reasons=["非大风风险"], warning_pairs=[],
    ))
    fallback.assert_not_called()
    assert result.context.risk_tags == ["low_visibility"]
    assert result.advice == result.snippets == []


@pytest.mark.parametrize("metric,value,tag,expected", [
    ("weather_text", "雷阵雨", "severe_weather", {"thunderstorm", "rainfall"}),
    ("warning_type", "大雾", "weather_warning", {"low_visibility"}),
    ("precip", 3, "precipitation", {"rainfall"}),
    ("pop", 95, "precipitation_probability", {"rainfall"}),
])
def test_rule_values_resolve_risk_without_tokenizing(monkeypatch, metric, value, tag, expected):
    hit = RuleHit(metric=metric, actual_value=value, risk_tag=tag, decision="禁飞",
                  operator="in", threshold=value, label="命中规则")
    payload = build_knowledge_request_from_rule_context(
        task_type="cruise", overall_decision="禁飞", rule_hits=[hit], risk_reasons=["高风险"],
    )
    fallback = Mock(side_effect=AssertionError("structured rule should not use jieba"))
    monkeypatch.setattr(rag, "infer_risk_tags", fallback)
    result = rag.retrieve_knowledge_by_request(payload)
    fallback.assert_not_called()
    assert set(result.context.risk_tags) == expected | {tag}


def test_generic_warning_uses_text_but_does_not_invent_a_wind_or_warning_match(monkeypatch):
    fallback = Mock(wraps=rag.infer_risk_tags)
    monkeypatch.setattr(rag, "infer_risk_tags", fallback)
    result = rag.retrieve_knowledge_by_request(KnowledgeRetrievalRequest(
        task_type="cruise", overall_decision="慎飞", risk_tags=["weather_warning"],
        risk_reasons=["高风险预警：大雾yellow"],
    ))
    fallback.assert_called_once()
    assert set(result.context.risk_tags) == {"weather_warning", "low_visibility"}
    assert result.advice == result.snippets == []


def test_suitable_window_summary_does_not_initialize_tokenizer(monkeypatch):
    fallback = Mock(side_effect=AssertionError("suitable window has no risk to infer"))
    monkeypatch.setattr(rag, "infer_risk_tags", fallback)
    response = rag.retrieve_knowledge_by_request(KnowledgeRetrievalRequest(
        task_type="cruise", scene="recommend", overall_decision="适飞",
        risk_reasons=["窗口内小时结果均为适飞"], warning_pairs=[],
    ))
    fallback.assert_not_called()
    assert response.context.risk_tags == []
    assert [item.id for item in response.advice] == ["advice-recommend-window-001"]


def _no_windows(warnings=None):
    return RecommendationResponse(
        request={"location": "东丽区", "date": "2026-12-16", "task_type": "cruise"},
        recommendation={"strategy": {"min_window_hours": 2}, "recommended_windows": []},
        warnings=warnings,
    )


@pytest.mark.parametrize("warnings", [None, {"warnings": []}, {"warnings": [{"event_type": " "}]}])
def test_no_window_and_no_conditions_skip_retrieval_and_show_hint(monkeypatch, warnings):
    lookup = Mock(side_effect=AssertionError("must skip retrieval"))
    monkeypatch.setattr(composer, "retrieve_knowledge_by_request", lookup)
    response = composer.compose_recommendation_response(_no_windows(warnings))
    lookup.assert_not_called()
    assert not response.allow_execute and not response.recommended_windows
    assert response.details["advice"] == response.details["knowledge_snippets"] == []
    assert response.details["knowledge_retrieval_status"] == "skipped"
    assert "调整" in response.summary and "窗口" in response.summary
    assert not response.llm_used


def test_no_window_preserves_reason_and_skips_llm(monkeypatch):
    llm = Mock(side_effect=AssertionError("no evidence for an LLM explanation"))
    monkeypatch.setattr(response_explainer, "generate_text", llm)
    original = _no_windows()
    original.empty_reason = "可用小时未形成满足最短时长要求的连续窗口。"
    response = composer.compose_recommendation_response(original)
    llm.assert_not_called()
    assert original.empty_reason in response.summary
    assert response.explanation == response.summary
    assert response.risk_reasons == []


def test_empty_comparison_does_not_get_unrelated_weather_advice(monkeypatch):
    lookup = Mock(side_effect=AssertionError("must skip retrieval"))
    monkeypatch.setattr(composer, "retrieve_knowledge_by_request", lookup)
    response = composer.compose_comparison_response(MultiLocationComparisonResponse(request={"task_type": "cruise"}))
    lookup.assert_not_called()
    assert response.details["advice"] == response.details["knowledge_snippets"] == []


def test_empty_business_request_skips_both_retrievers():
    lookup = Mock()
    response = rag.retrieve_knowledge_by_request(KnowledgeRetrievalRequest(
        scene="recommend", task_type="cruise", city="天津", risk_reasons=["  "], warning_pairs=[],
    ), retriever=lookup)
    lookup.retrieve.assert_not_called()
    assert response.retrieval_status == "skipped"
    assert response.retrieval_metadata["attempts"] == []
    assert response.retrieval_message and response.advice == response.snippets == []


def test_no_window_with_warning_keeps_only_supported_warning_advice():
    response = composer.compose_recommendation_response(_no_windows({
        "has_warning": True, "warning_count": 1,
        "warnings": [{"event_type": "大风", "warning_level": "orange"}],
    }))
    for field in ("advice", "knowledge_snippets"):
        assert {item["id"] for item in response.details[field]} == {"advice-warning-orange-cancel-002"}


def test_standalone_question_does_not_require_business_evidence():
    result = rag.retrieve_knowledge_by_request(KnowledgeRetrievalRequest(
        task_type="cruise", query="黄色预警建议",
    ))
    assert "advice-warning-yellow-caution-001" in {item.id for item in result.snippets}
