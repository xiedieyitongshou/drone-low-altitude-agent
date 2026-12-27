from datetime import timedelta

from app.db.models import MissionTask
from app.services import task_orchestrator as orch
from app.services.task_reference import parse_reference
from app.utils.timezone import now_in_app_timezone
from test_mission_task_execution_api import build_artifacts
from test_task_creation_idempotency import operation_factory  # noqa: F401


def seed(factory, monkeypatch, *cities):
    monkeypatch.setenv("NL_PARSER_MODE", "hybrid")
    monkeypatch.setenv("NL_PARSER_STRATEGY", "semantic_v1")
    monkeypatch.setattr("app.services.mission_task_execution.evaluate_cruise_request_with_artifacts", build_artifacts)
    with factory.begin() as db:
        for i, city in enumerate(cities):
            db.add(MissionTask(id=str(i), title=city + str(i), user_id="owner" if i else "other",
                location_text=city, task_type="inspection", start_time="09:00", end_time="11:00",
                task_date=(now_in_app_timezone().date() + timedelta(days=1)).isoformat()))


def ask(factory, query):
    with factory() as db:
        return orch.orchestrate_task_query(query, user_id="owner", session_id="ref", db=db)


def test_dates_are_not_execution_overrides():
    assert "created_date" in parse_reference("重评昨天创建的深圳巡检任务")[1]
    assert "task_date" in parse_reference("重评明天执行的深圳巡检任务")[1]
    assert parse_reference("重新评估当前任务") is None
    assert parse_reference("不要重评深圳任务") is None


def test_unique_switches_owner_and_clears_windows(operation_factory, monkeypatch):
    seed(operation_factory, monkeypatch, "深圳", "深圳", "广州")
    orch.session_memory_store.set("ref", {"current_task_id": "2", "current_task_version": 7,
        "last_recommended_windows": [{"rank": 1}], "search_id": "old"}, user_id="owner")
    result = ask(operation_factory, "帮我重新评估明天执行的深圳巡检任务")
    assert result.success, result
    state = orch.session_memory_store.get("ref", user_id="owner")
    assert state["current_task_id"] == "1"
    assert "last_recommended_windows" not in state and "search_id" not in state
    with operation_factory() as db:
        assert [db.get(MissionTask, str(i)).version for i in range(3)] == [1, 2, 1]


def test_multi_select(operation_factory, monkeypatch):
    seed(operation_factory, monkeypatch, "深圳", "深圳", "深圳")
    result = ask(operation_factory, "重评深圳巡检任务")
    assert not result.success, result
    options = result.fallback["task_choices"]
    assert len(options["items"]) == 2
    assert not ask(operation_factory, "第九个").success
    result = ask(operation_factory, "第二个")
    assert result.success and result.intent == "evaluate_task", result
    assert result.parsed["task_id"] == options["items"][1]["id"]


def test_no_match_and_stale_selection(operation_factory, monkeypatch):
    seed(operation_factory, monkeypatch, "广州", "深圳湾")
    assert "没有匹配" in ask(operation_factory, "重新评估广州任务").message
    assert not ask(operation_factory, "重评深圳任务").success
    with operation_factory.begin() as db:
        db.get(MissionTask, "1").title = "已修改"
    result = ask(operation_factory, "第一个")
    assert result.fallback["error_code"] == "TASK_VERSION_CONFLICT"
    assert not result.success

def test_navigation_does_not_bind_or_write(operation_factory, monkeypatch):
    seed(operation_factory, monkeypatch, "广州", "深圳")
    assert ask(operation_factory, "查看任务详情").fallback["page"] == "/tasks"
    assert ask(operation_factory, "查看历史对话").fallback["page"] == "/history"
    assert not orch.session_memory_store.get("ref", user_id="owner")


def test_candidate_batch_and_explicit_window_are_distinct(operation_factory, monkeypatch):
    seed(operation_factory, monkeypatch, "广州", "深圳", "深圳")
    options = ask(operation_factory, "重评深圳任务").fallback["task_choices"]
    token = "第1个任务#" + options["batch"]
    assert not ask(operation_factory, "第1个任务#ffffffffffff").success
    assert ask(operation_factory, token).success
    assert not ask(operation_factory, token).success
    from app.services.task_reference import CHOICE
    assert not CHOICE.fullmatch("第一个窗口")


def test_unsupported_reference_does_not_use_active_id(operation_factory, monkeypatch):
    seed(operation_factory, monkeypatch, "广州", "深圳")
    orch.session_memory_store.set("ref", {"current_task_id": "1"}, user_id="owner")
    monkeypatch.setattr("app.services.semantic_task_parser._generate",
                        lambda *args: {"intent": "evaluate_task", "action": "task", "values": {}})
    result = ask(operation_factory, "昨天创建的广州任务可以飞吗")
    assert not result.success
    assert result.fallback["missing_fields"] == ["task_id"]
    with operation_factory() as db:
        assert db.get(MissionTask, "1").version == 1


def test_date_boundary_and_different_actions(operation_factory, monkeypatch):
    from datetime import datetime
    from app.services.task_reference import search_owned
    seed(operation_factory, monkeypatch, "广州", "深圳", "深圳")
    with operation_factory.begin() as db:
        db.get(MissionTask, "1").created_at = datetime(2026, 11, 9, 15, 59)
        db.get(MissionTask, "2").created_at = datetime(2026, 11, 9, 16)
    with operation_factory() as db:
        assert [row["id"] for row in search_owned(db, "owner", {"created_date": "2026-11-10"})] == ["2"]
    for action, intent in [("推荐窗口", "recommend_task"), ("地点比选", "compare_task"), ("起飞前检查", "preflight_check_task")]:
        result = ask(operation_factory, "给深圳巡检任务" + action)
        assert result.fallback["task_choices"]["intent"] == intent
    assert not ask(operation_factory, "重评海口任务").success
    assert not ask(operation_factory, "第二个任务").success
