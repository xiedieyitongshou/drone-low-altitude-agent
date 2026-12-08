from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.services.nl_parser import ParsedTaskRequest
from app.services.semantic_validation import SemanticConflictError, validate_model_candidate


NOW = datetime(2026, 12, 8, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
QUERY = "深圳2026年12月9日14:00到16:00适合做无人机巡检吗？"


def candidate(intent="evaluate", **updates):
    parsed = {"location": "深圳", "date": "2026-12-09", "start_time": "14:00",
              "end_time": "16:00", "task_type": "inspection"}
    parsed.update(updates)
    return ParsedTaskRequest(intent, "/cruise/evaluate", parsed, [], parser_source="llm")


def validate(result, query=QUERY, context=None):
    return validate_model_candidate(query, result, context=context, reference_time=NOW)


@pytest.mark.parametrize("field,value", [
    ("location", "广州"), ("date", "2026-12-10"), ("start_time", "15:00"),
    ("end_time", "17:00"), ("task_type", "survey"),
])
def test_schema_valid_semantic_mutations_are_rejected(field, value):
    with pytest.raises(SemanticConflictError) as caught:
        validate(candidate(**{field: value}))
    error = caught.value
    assert field in error.missing_fields
    assert field not in error.parsed
    assert error.semantic_validation["requires_clarification"]
    assert any(c["field"] == field and c["status"] == "conflict" for c in error.semantic_validation["checks"])


@pytest.mark.parametrize("query,updates", [
    (QUERY, {}),
    ("深圳明天下午2点到4点适合巡检吗", {}),
    ("深圳市明天下午2点到4点适合巡检吗", {}),
    ("深圳明天23点到次日1点巡检", {"start_time": "23:00", "end_time": "01:00"}),
    ("深圳明天下午两点到四点适合巡检吗", {}),
    ("不是深圳，改成广州，明天14点到16点巡检", {"location": "广州"}),
    ("不是深圳而是广州，明天14点到16点巡检", {"location": "广州"}),
])
def test_correct_candidates_are_not_rejected(query, updates):
    result = validate(candidate(**updates), query)
    assert not result.semantic_validation["requires_clarification"]


def test_unsupported_chinese_clock_is_unverified_not_silently_certified():
    result = validate(candidate(), "深圳明天下午两点到四点适合巡检吗")
    checks = {c["field"]: c for c in result.semantic_validation["checks"]}
    assert checks["start_time"]["status"] == "unverified"
    assert result.semantic_validation["status"] == "unverified"


def test_schema_valid_wrong_operation_is_rejected():
    with pytest.raises(SemanticConflictError) as caught:
        validate(candidate(intent="create_task"))
    assert caught.value.intent is None
    assert "intent" in caught.value.missing_fields


@pytest.mark.parametrize("field,value", [("date", "2026-12-10"), ("start_time", "15:00"), ("task_type", "survey")])
def test_unmentioned_conditions_cannot_be_changed_by_the_model(field, value):
    context = {"intent": "evaluate", **candidate().parsed}
    with pytest.raises(SemanticConflictError) as caught:
        validate(candidate(location="广州", **{field: value}), "地点改成广州，其他条件不变", context)
    check = next(c for c in caught.value.semantic_validation["checks"] if c["field"] == field)
    assert check["status"] == "conflict" and check["source"] == "context"


def test_explicit_keep_date_and_contextual_operation_are_checked():
    context = {"intent": "evaluate", **candidate().parsed}
    with pytest.raises(SemanticConflictError) as caught:
        validate(candidate(intent="recommend", location="广州", date="2026-12-10"), "地点改广州，日期不变", context)
    assert {"date", "intent"} <= set(caught.value.missing_fields)


def test_explicit_date_change_overrides_history():
    context = {"intent": "evaluate", **candidate().parsed}
    result = validate(candidate(date="2026-12-10"), "日期改成后天，其他不变", context)
    assert not result.semantic_validation["requires_clarification"]
    check = next(c for c in result.semantic_validation["checks"] if c["field"] == "date")
    assert check["source"] == "rule"


@pytest.mark.parametrize("field,value", [("task_id", "bbbbbbbbbbbbbbbb"), ("window_rank", 2)])
def test_current_task_and_window_rank_cannot_be_swapped(field, value):
    context = {"intent": "recommend_task", "current_task_id": "aaaaaaaaaaaaaaaa"}
    result = candidate(intent="select_task_window", task_id="aaaaaaaaaaaaaaaa", window_rank=1)
    result.parsed[field] = value
    with pytest.raises(SemanticConflictError) as caught:
        validate(result, "选择第一个窗口", context)
    assert field in caught.value.missing_fields


def test_multiple_possible_dates_require_clarification_without_guessing():
    with pytest.raises(SemanticConflictError) as caught:
        validate(candidate(), "深圳明天或者后天14点到16点巡检")
    check = next(c for c in caught.value.semantic_validation["checks"] if c["field"] == "date")
    assert check["reason"] == "ambiguous_input"


def test_unresolved_negation_is_not_executed_as_a_positive_command():
    with pytest.raises(SemanticConflictError):
        validate(candidate(intent="create_task"), "不要创建深圳明天14点到16点巡检任务")


def test_comparison_location_order_and_city_suffix_are_equivalent():
    result = candidate(intent="compare", locations=["深圳市", "广州"])
    validate(result, "广州和深圳明天14点到16点哪个适合巡检")
    check = next(c for c in result.semantic_validation["checks"] if c["field"] == "locations")
    assert check["status"] == "consistent"


@pytest.mark.parametrize("query,rank", [("不选择第一个窗口，选择第二个窗口", 2), ("选择第5个窗口", 5)])
def test_positive_window_selection_wins_over_negation_and_previous_action(query, rank):
    result = candidate(intent="select_task_window", task_id="aaaaaaaaaaaaaaaa", window_rank=rank)
    validate(result, query, {"intent": "recommend_task", "current_task_id": "aaaaaaaaaaaaaaaa"})


def test_explicit_from_to_date_correction_does_not_use_the_old_date():
    validate(candidate(date="2026-12-10"), "深圳日期从明天改成后天，14点到16点巡检")


def test_new_place_outside_rule_coverage_is_not_overwritten_by_old_context():
    result = validate(candidate(location="Bay-A"), "Bay-A明天下午2点到4点巡检", {"intent": "evaluate", **candidate().parsed})
    check = next(c for c in result.semantic_validation["checks"] if c["field"] == "location")
    assert check["status"] == "unverified"


@pytest.mark.parametrize("query,field", [("深圳2026年2月30日14点到16点巡检", "date"),
                                          ("深圳明天14:99到16:00巡检", "start_time")])
def test_invalid_explicit_input_cannot_be_replaced_with_a_model_guess(query, field):
    with pytest.raises(SemanticConflictError) as caught:
        validate(candidate(), query)
    assert field in caught.value.missing_fields


def test_new_task_cannot_copy_the_previous_tasks_unspecified_date_and_times():
    context = {"intent": "create_task", **candidate().parsed}
    with pytest.raises(SemanticConflictError) as caught:
        validate(candidate(intent="create_task"), "创建一个深圳巡检任务", context)
    assert {"date", "start_time", "end_time"} <= set(caught.value.missing_fields)
    assert all(c["reason"] == "new_task_context_not_allowed" for c in caught.value.semantic_validation["checks"]
               if c["field"] in {"date", "start_time", "end_time"})


def test_pending_creation_may_inherit_its_own_confirmed_date_and_times():
    context = {"intent": "create_task", "pending_task_intent": "create_task", **candidate().parsed}
    result = validate(candidate(intent="create_task", location="广州"), "地点改成广州，其他不变", context)
    assert not result.semantic_validation["requires_clarification"]


def test_unmentioned_task_type_uses_the_profile_default_instead_of_a_model_guess():
    with pytest.raises(SemanticConflictError) as caught:
        validate(candidate(), "深圳明天14点到16点能飞吗", {"task_type": "survey"})
    assert "task_type" in caught.value.missing_fields


@pytest.mark.parametrize("field", ["location", "date", "intent"])
def test_pending_semantic_conflict_requires_an_explicit_correction(field):
    context = {"intent": "evaluate", **candidate().parsed, "semantic_pending_fields": [field]}
    with pytest.raises(SemanticConflictError) as caught:
        validate(candidate(), "好", context)
    assert any(c["field"] == field and c["reason"] == "awaiting_correction"
               for c in caught.value.semantic_validation["checks"])


@pytest.mark.parametrize("mode", ["hybrid", "rule"])
def test_rule_fallback_cannot_bypass_an_unresolved_semantic_conflict(monkeypatch, mode):
    from app.services.task_orchestrator import _parse_task_query

    monkeypatch.setenv("NL_PARSER_MODE", mode)
    monkeypatch.setattr("app.services.task_orchestrator.parse_natural_language_request_with_llm", lambda *args, **kwargs: None)
    context = {"intent": "evaluate", **candidate().parsed, "semantic_pending_fields": ["location"]}
    with pytest.raises(SemanticConflictError) as caught:
        _parse_task_query("好", context=context)
    assert any(c["reason"] == "awaiting_correction" for c in caught.value.semantic_validation["checks"])


def test_long_uncovered_residual_text_does_not_use_unbounded_location_trimming():
    result = validate(candidate(), "其他条件" * 2000 + "X明天14点到16点巡检")
    check = next(c for c in result.semantic_validation["checks"] if c["field"] == "location")
    assert check["status"] == "unverified"
