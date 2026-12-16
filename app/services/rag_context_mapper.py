from datetime import date

from app.schemas import KnowledgeRetrievalRequest
from app.schemas.advice import KnowledgeScene
from app.schemas.assessment import CruiseAssessmentAdvice, RuleHit
from app.schemas.weather import LocationInfo


RISK_TERMS = {
    "high_wind": {"风速", "大风", "风力", "强风", "阵风", "雷雨大风", "雷暴大风"},
    "rainfall": {
        "雨", "小雨", "中雨", "大雨", "暴雨", "大暴雨", "特大暴雨", "阵雨", "雷阵雨", "雷雨",
        "雨势", "雨量", "小到中雨", "中到大雨", "大到暴雨", "暴雨到大暴雨", "大暴雨到特大暴雨",
        "降雨", "降雨量", "降水", "降水量", "强降水", "短时强降水", "雷雨大风",
    },
    "thunderstorm": {"雷", "雷电", "雷暴", "雷阵雨", "雷雨", "强对流", "雷雨大风", "雷暴大风"},
    "high_humidity": {"湿度", "高湿"},
    "low_visibility": {"雾", "大雾", "浓雾", "能见度", "低能见度"},
}


def risk_tags_for_terms(terms: set[str]) -> list[str]:
    """Match complete weather events or tokens, never substrings of a risk label."""
    return [tag for tag, keywords in RISK_TERMS.items() if not keywords.isdisjoint(terms)]


def build_knowledge_request_from_assessment(
    *,
    task_type: str,
    assessment: CruiseAssessmentAdvice,
    scene: KnowledgeScene = "evaluate",
    location: LocationInfo | None = None,
    as_of: date | None = None,
    warning_items: list[dict[str, object]] | None = None,
    region: str | None = None,
    province: str | None = None,
    city: str | None = None,
    top_k: int = 3,
) -> KnowledgeRetrievalRequest:
    return build_knowledge_request_from_rule_context(
        scene=scene,
        location=location,
        as_of=as_of,
        task_type=task_type,
        overall_decision=str(assessment.overall_decision),
        risk_reasons=list(assessment.summary_risk_factors),
        rule_hits=list(assessment.rule_hits),
        warning_items=warning_items or [],
        region=region,
        province=province,
        city=city,
        top_k=top_k,
    )


def build_knowledge_request_from_rule_context(
    *,
    task_type: str,
    overall_decision: str | None,
    risk_reasons: list[str],
    scene: KnowledgeScene = "evaluate",
    location: LocationInfo | None = None,
    as_of: date | None = None,
    rule_hits: list[RuleHit] | None = None,
    warning_items: list[dict[str, object]] | None = None,
    region: str | None = None,
    province: str | None = None,
    city: str | None = None,
    top_k: int = 3,
) -> KnowledgeRetrievalRequest:
    warning_items = warning_items or []
    pairs = [
        (str(item["event_type"]) if item.get("event_type") else None,
         str(item["warning_level"]) if item.get("warning_level") else None)
        for item in warning_items
    ]
    if location:
        region = location.name
        province = location.adm1 or province
        city = location.adm2 or city
        if not city and province and province.removesuffix("市") in {"北京", "天津", "上海", "重庆"}:
            city = province
    return KnowledgeRetrievalRequest(
        scene=scene,
        as_of=as_of,
        task_type=task_type,
        overall_decision=overall_decision,
        risk_reasons=list(risk_reasons),
        risk_tags=collect_risk_tags_from_rule_hits(rule_hits or []),
        warning_pairs=pairs,
        warning_types=[event for event, _ in pairs if event],
        warning_levels=[level for _, level in pairs if level],
        region=region,
        province=province,
        city=city,
        top_k=top_k,
    )


def collect_risk_tags_from_rule_hits(rule_hits: list[RuleHit]) -> list[str]:
    tags: list[str] = []
    events: set[str] = set()
    for hit in rule_hits:
        tag = (hit.risk_tag or "").strip()
        if tag and tag not in tags:
            tags.append(tag)
        if hit.metric in {"weather_text", "warning_type"} and isinstance(hit.actual_value, str):
            events.add(hit.actual_value.strip())
    tags.extend(tag for tag in risk_tags_for_terms(events) if tag not in tags)
    return tags
