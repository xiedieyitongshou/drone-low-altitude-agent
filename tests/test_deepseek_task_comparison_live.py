"""Opt-in actual-model validation of the new task-comparison tool route."""
import pytest
from test_deepseek_regression import live_case, query, pytestmark  # noqa: F401
from test_deepseek_recommendation_live import final_result, tool_result, pending_search, hourly_counts, verify_windows


@pytest.mark.parametrize("runtime", ["loop", "legacy"])
def test_deepseek_task_comparison_returns_feasible_windows_directly(live_case, monkeypatch, runtime):
    from app.db.models import MissionTask
    from app.db.session import SessionLocal
    from app.services.session_memory import session_memory_store

    case = live_case
    monkeypatch.setenv("AGENT_RUNTIME_MODE", runtime)
    case.weather_wind_by_location = {"深圳": "100", "佛山": "100"}
    created = query(case, f"创建一个深圳{case.day_text}14:00到18:00的巡检任务，候选地点有广州和佛山，至少连续2小时，只要适飞")
    task_id = tool_result(case, created, "create_mission_task")["id"]
    compared = query(case, "比选这个任务的候选地点")
    tool_result(case, compared, "compare_mission_task_locations")
    result = final_result(case, compared)
    search = result["search"]
    context = session_memory_store.get(case.name, user_id=case.user_id) or {}
    case.check("comparison_finishes_without_clarification", compared.intent == "compare_task"
        and compared.agent_runtime["status"] == "completed" and not result["requires_clarification"]
        and not context.get("pending_task"))
    case.check("only_comparison_tool_called", [item["tool"] for item in case.turns[-1]["tool_inputs"]] == ["compare_mission_task_locations"])
    case.check("feasible_comparison_never_starts_alternatives", search["search_kind"] == "comparison"
        and search["task_id"] == task_id and search["flow_status"] == "finished" and search["outcome"] == "found_primary"
        and search["alternative_search_count"] == 0 and search["allow_location_change"] is None)
    case.check("only_feasible_location_recommended", [item["location"] for item in result["comparison"]["top_k_locations"]] == ["广州"])
    case.check("each_initial_location_checked_once", hourly_counts(case) == {"深圳": 1, "广州": 1, "佛山": 1})
    verify_windows(case, result)
    with SessionLocal() as db:
        task = db.get(MissionTask, task_id)
        case.check("comparison_does_not_apply_location_or_window", task.location_text == "深圳" and task.selected_window_json is None)
    selected = tool_result(case, query(case, "选择第一个窗口"), "select_mission_task_window")
    window = result["recommendation"]["recommended_windows"][0]
    case.check("first_batch_window_can_be_selected", selected["location"] == "广州" and selected["status"] == "scheduled"
        and selected["selected_window"]["window_id"] == window["window_id"])
    case.check("selection_does_not_rerun_weather", hourly_counts(case) == {"深圳": 1, "广州": 1, "佛山": 1})
    case.completed = True


@pytest.mark.parametrize("runtime", ["loop", "legacy"])
def test_deepseek_task_comparison_then_once_alternatives(live_case, monkeypatch, runtime):
    from app.db.models import MissionTask
    from app.db.session import SessionLocal
    case = live_case
    monkeypatch.setenv("AGENT_RUNTIME_MODE", runtime)
    case.weather_wind_by_location = {"深圳": "100", "广州": "100", "佛山": "100"}
    created = query(case, f"创建一个深圳{case.day_text}14:00到18:00的巡检任务，候选地点有广州和佛山，至少连续2小时，只要适飞")
    task_id = tool_result(case, created, "create_mission_task")["id"]
    pending = query(case, "比选这个任务的候选地点")
    search_id = pending_search(case, pending)
    case.check("comparison_used_model_and_new_task_tool", pending.intent == "compare_task" and pending.parser_source == "llm"
        and [item["tool"] for item in case.turns[-1]["tool_inputs"]] == ["compare_mission_task_locations"])
    case.check("each_initial_location_checked_once", hourly_counts(case) == {"深圳": 1, "广州": 1, "佛山": 1})
    with SessionLocal() as db:
        first = db.get(MissionTask, task_id).metadata_json["latest_recommendation"]
        case.check("asks_only_after_completed_comparison_has_no_feasible_result", first["search"]["search_id"] == search_id
            and first["search"]["flow_status"] == "awaiting_permission" and first["search"]["alternative_search_count"] == 0
            and len(first["comparison"]["comparisons"]) == 3
            and all(item["available"] and not item["feasible"] for item in first["comparison"]["comparisons"])
            and not first["recommendation"]["recommended_windows"])
    authorization = "可以，试试中山，时间不变"
    continued = query(case, authorization, operation_id="authorize-one-comparison-batch")
    result = final_result(case, continued)
    case.check("reused_existing_alternative_tool", [item["tool"] for item in case.turns[-1]["tool_inputs"]] == ["recommend_alternative_windows"])
    case.check("one_batch_preserves_comparison_and_constraints", result["search"]["alternative_search_count"] == 1
        and result["search"]["search_id"] == search_id and result["search"]["search_kind"] == "comparison"
        and result["comparison"]["request"]["risk_policy"] == "suitable_only")
    case.check("authorization_only_checks_new_location", hourly_counts(case) == {"深圳": 1, "广州": 1, "佛山": 1, "中山": 1})
    windows = result["recommendation"]["recommended_windows"]
    case.check("new_location_has_suitable_windows", bool(windows) and all(window["location"] == "中山"
        and window["overall_decision"] == "适飞" and window["duration_hours"] >= 2 for window in windows))
    before = list(case.weather_calls)
    repeated = query(case, authorization, operation_id="authorize-one-comparison-batch")
    case.check("same_authorization_replays_without_tool_or_weather", repeated.result == continued.result
        and not case.turns[-1]["tool_inputs"] and case.weather_calls == before)
    replay = query(case, "继续")
    case.check("continue_does_not_search_again", final_result(case, replay)["search"]["alternative_search_count"] == 1 and case.weather_calls == before)
    selected = tool_result(case, query(case, "选择第一个窗口"), "select_mission_task_window")
    case.check("selected_location_and_window_applied", selected["location"] == "中山"
        and selected["selected_window"]["window_id"] == windows[0]["window_id"])
    checked = tool_result(case, query(case, "执行前复核这个任务"), "preflight_check_mission_task")
    case.check("preflight_checks_selected_location", checked["request"]["location"] == "中山" and checked["advice"]["allow_cruise"] is True)
    case.check("initial_locations_not_repeated", hourly_counts(case) == {"深圳": 1, "广州": 1, "佛山": 1, "中山": 2})
    with SessionLocal() as db:
        task = db.get(MissionTask, task_id)
        case.check("persisted_task_matches_choice", task.location_text == "中山" and task.status == "recheck")
    case.completed = True
