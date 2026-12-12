"""Real DeepSeek + actual recommendation/task tools with deterministic weather."""
from collections import Counter

import pytest

from test_deepseek_regression import live_case, query, pytestmark  # noqa: F401


def final_result(case, response):
    case.check("request_succeeded", response.success)
    payload = response.result or {}
    return payload.get("final_business_result") or payload


def tool_result(case, response, name):
    case.check("request_succeeded", response.success)
    case.check("real_model_parser_used", response.parser_source == "llm")
    case.check("model_called_for_this_turn", case.turns[-1]["model_attempt_count"] > 0)
    payload = response.result or {}
    if payload.get("tool_results"):
        result = payload["tool_results"][name]
        case.check("expected_tool_succeeded", result["success"])
        return result["data"]
    case.check("expected_tool_called", [row["tool"] for row in case.turns[-1]["tool_inputs"]] == [name])
    return payload


def hourly_counts(case):
    return Counter(row["location"] for row in case.weather_calls if row["operation"] == "hourly")


def pending_search(case, response, field="allow_location_change"):
    from app.services.session_memory import session_memory_store
    context = session_memory_store.get(case.name, user_id=case.user_id) or {}
    pending = context.get("pending_task") or {}
    case.turns[-1]["persisted_pending_task"] = pending
    case.check("clarifies_after_successful_empty_result", not response.success
        and response.agent_runtime["status"] == "needs_clarification"
        and (response.fallback or {}).get("error_code") is None
        and field in pending.get("missing_fields", [])
        and bool(pending.get("parsed", {}).get("search_id")))
    return pending["parsed"]["search_id"]


def verify_windows(case, payload):
    from app.services.weather.validation import weather_datetime
    windows = payload["recommendation"]["recommended_windows"]
    case.check("has_alternative_windows", bool(windows))
    for window in windows:
        case.check("window_belongs_to_authorized_location", window["location"] == "广州" and window["location_id"] == "广州")
        start, end = weather_datetime(window["start_time"]), weather_datetime(window["end_time"])
        case.check("date_and_time_constraints_preserved", start.date().isoformat() == case.date and start.hour >= 14 and end.hour <= 18 and start < end)
        case.check("minimum_duration_preserved", window["duration_hours"] >= 2)
        case.check("window_is_suitable", window["overall_decision"] == "适飞")
        case.check("server_window_identity_present", bool(window["window_id"]) and bool(window["recommendation_id"]))


def test_deepseek_single_location_returns_primary_window(live_case):
    case = live_case
    response = query(case, f"推荐广州{case.day_text}14:00到18:00的巡检窗口，至少连续2小时，只要适飞")
    tool_result(case, response, "recommend_flight_windows")
    result = final_result(case, response)
    case.check("standalone_recommendation_returns_directly", response.intent == "recommend"
        and response.agent_runtime["plan_actions"] == ["call_tool", "respond_directly"]
        and not result["requires_clarification"] and result["search"]["outcome"] == "found_primary"
        and result["search"]["alternative_search_count"] == 0 and not result["search"]["task_id"])
    case.check("standalone_recommendation_only_queries_requested_location", hourly_counts(case) == {"广州": 1})
    verify_windows(case, result)
    case.completed = True


def test_deepseek_no_window_clarification(live_case):
    case = live_case
    case.weather_wind_by_location = {"深圳": "100", "佛山": "100"}
    first = query(case, f"推荐深圳{case.day_text}14:00到18:00的巡检窗口，至少连续2小时，只要适飞")
    case.check("primary_request_used_real_model", first.parser_source == "llm" and bool(case.model_calls))
    search_id = pending_search(case, first)
    case.check("only_primary_location_queried_before_permission", hourly_counts(case) == {"深圳": 1})
    case.check("primary_tool_completed_successfully", case.turns[0]["tool_inputs"][0]["tool"] == "recommend_flight_windows")
    models_before = len(case.model_calls)
    authorized = query(case, "可以换地点")
    case.check("permission_alone_keeps_same_search", pending_search(case, authorized, "candidate_locations") == search_id)
    case.check("no_weather_before_candidates", hourly_counts(case) == {"深圳": 1})
    second = query(case, "试试广州和佛山，时间不变")
    payload = final_result(case, second)
    case.check("same_search_after_clarification", payload["search"]["search_id"] == search_id)
    case.check("one_alternative_batch", payload["search"]["alternative_search_count"] == 1)
    case.check("primary_not_requeried", hourly_counts(case) == {"深圳": 1, "广州": 1, "佛山": 1})
    case.check("continuation_is_explicit_rule_path", second.parser_source == "rule" and len(case.model_calls) == models_before)
    verify_windows(case, payload)
    case.completed = True


def test_deepseek_one_alternative_batch(live_case):
    case = live_case
    case.weather_wind_by_location = {"深圳": "100", "佛山": "100"}
    text = f"推荐深圳{case.day_text}14:00到18:00的巡检窗口，至少连续2小时，没窗口可以去广州和佛山，只要适飞"
    response = query(case, text, operation_id="recommend-once")
    payload = final_result(case, response)
    case.check("primary_used_real_model", response.parser_source == "llm" and bool(case.model_calls))
    case.check("planner_emits_second_plan", response.agent_runtime["plan_actions"] == ["call_tool", "call_tool", "respond_directly"])
    case.check("two_distinct_tools", [row["tool"] for row in case.turns[-1]["tool_inputs"]] == ["recommend_flight_windows", "recommend_alternative_windows"])
    case.check("one_batch_three_locations", payload["search"]["alternative_search_count"] == 1 and hourly_counts(case) == {"深圳": 1, "广州": 1, "佛山": 1})
    verify_windows(case, payload)
    calls_before, model_before = list(case.weather_calls), len(case.model_calls)
    replay = query(case, text, operation_id="recommend-once")
    case.check("same_operation_replays_without_weather_or_model", replay.result == response.result and case.weather_calls == calls_before and len(case.model_calls) == model_before)
    continued = query(case, "继续", operation_id="continue-exhausted-once")
    case.check("new_operation_does_not_refund_search_count", final_result(case, continued)["search"]["alternative_search_count"] == 1 and case.weather_calls == calls_before)
    case.completed = True


def test_deepseek_no_window_decline(live_case):
    case = live_case
    case.weather_wind_by_location = {"深圳": "100"}
    first = query(case, f"推荐深圳{case.day_text}14:00到18:00的巡检窗口，至少连续2小时")
    case.check("real_model_primary_request", first.parser_source == "llm" and bool(case.model_calls))
    pending_search(case, first)
    declined = query(case, "不能换地点")
    payload = final_result(case, declined)
    case.check("decline_preserved", payload["search"]["allow_location_change"] is False)
    case.check("no_alternative_batch", payload["search"]["alternative_search_count"] == 0 and hourly_counts(case) == {"深圳": 1})
    case.check("no_feasible_window_in_original_scope", payload["search"]["outcome"] == "no_feasible_window")
    case.completed = True


def test_deepseek_alternatives_exhausted(live_case):
    case = live_case
    case.weather_wind_by_location = {"深圳": "100", "广州": "100", "佛山": "100"}
    first = query(case, f"推荐深圳{case.day_text}14:00到18:00的巡检窗口，至少连续2小时，没窗口可以去广州和佛山")
    payload = final_result(case, first)
    case.check("real_model_primary_request", first.parser_source == "llm" and bool(case.model_calls))
    case.check("exhausted_scope_is_explicit", payload["search"]["outcome"] == "no_feasible_window" and not payload["recommendation"]["recommended_windows"])
    before = list(case.weather_calls)
    second = query(case, "继续")
    case.check("no_second_search_after_exhaustion", final_result(case, second)["search"]["alternative_search_count"] == 1 and case.weather_calls == before)
    case.completed = True


@pytest.mark.parametrize("runtime", ["loop", "legacy"])
def test_deepseek_task_no_window_select_and_preflight(live_case, monkeypatch, runtime):
    from app.db.models import MissionTask
    from app.db.session import SessionLocal
    case = live_case
    monkeypatch.setenv("AGENT_RUNTIME_MODE", runtime)
    case.weather_wind_by_location = {"深圳": "100", "佛山": "100"}
    created = query(case, f"创建一个深圳{case.day_text}14:00到18:00的巡检任务，候选地点有广州和佛山")
    task_id = tool_result(case, created, "create_mission_task")["id"]
    pending = query(case, "给这个任务推荐窗口")
    pending_search(case, pending)
    case.check("task_recommendation_used_real_model", pending.parser_source == "llm" and case.turns[-1]["model_attempt_count"] > 0)
    case.check("no_unauthorized_candidate_read", hourly_counts(case) == {"深圳": 1})
    finished = query(case, "可以，试试广州和佛山，时间不变")
    payload = final_result(case, finished)
    case.check("task_has_one_alternative_batch", payload["search"]["alternative_search_count"] == 1)
    verify_windows(case, payload)
    with SessionLocal() as db:
        task = db.get(MissionTask, task_id)
        case.check("recommendation_does_not_apply_location_or_window", task.location_text == "深圳" and task.selected_window_json is None)
        version = task.version
    selected = query(case, "选择第一个窗口", operation_id="select-task-window-once")
    chosen = tool_result(case, selected, "select_mission_task_window")
    case.check("location_and_window_applied_together", chosen["location"] == "广州" and chosen["selected_window"]["location"] == "广州" and chosen["status"] == "scheduled")
    case.check("task_version_advanced", chosen["version"] > version)
    case.check("rank_resolved_to_server_window_id", case.turns[-1]["tool_inputs"][0]["input"]["window_id"] == payload["recommendation"]["recommended_windows"][0]["window_id"])
    checked = query(case, "执行前复核这个任务")
    preflight = tool_result(case, checked, "preflight_check_mission_task")
    case.check("preflight_uses_chosen_location", preflight["request"]["location"] == "广州" and preflight["advice"]["allow_cruise"] is True)
    case.check("preflight_uses_chosen_window", preflight["request"]["start_time"] == "14:00" and preflight["request"]["end_time"] == "18:00")
    case.check("weather_count_confirms_no_primary_rerun", hourly_counts(case) == {"深圳": 1, "广州": 2, "佛山": 1})
    with SessionLocal() as db:
        task = db.get(MissionTask, task_id)
        case.check("final_task_state_consistent", task.location_text == "广州" and task.status == "recheck" and task.selected_window_json["window_id"] == chosen["selected_window"]["window_id"])
    case.completed = True


def test_deepseek_create_task_location_omission_recovery(live_case):
    from sqlalchemy import select
    from app.db.models import MissionTask
    from app.db.session import SessionLocal
    case = live_case
    case.omit_task_location = True
    text = f"创建一个深圳{case.day_text}14:00到18:00的巡检任务，候选地点有广州和佛山"
    created = query(case, text, operation_id="omit-location-create-once")
    task_id = tool_result(case, created, "create_mission_task")["id"]
    check = next(row for row in created.semantic_validation["checks"] if row["field"] == "location")
    case.check("omitted_location_recovered_from_literal_primary", check["status"] == "consistent"
        and check["value"] == "深圳" and check["source"] == "rule"
        and check["reason"] == "explicit_input_recovered" and check["evidence"] == "深圳")
    case.check("one_model_response_without_extra_retry_or_question", len(case.model_calls) == 1 and not case.weather_calls)
    replay = query(case, text, operation_id="omit-location-create-once")
    case.check("idempotent_replay_keeps_one_model_call", replay.success and replay.parsed["task_id"] == task_id and len(case.model_calls) == 1)
    with SessionLocal() as db:
        tasks = db.scalars(select(MissionTask).where(MissionTask.user_id == case.user_id)).all()
        case.check("one_task_with_primary_not_candidate", len(tasks) == 1 and tasks[0].id == task_id and tasks[0].location_text == "深圳")
    case.completed = True
