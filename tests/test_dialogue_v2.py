"""State transition invariants independent of language model sampling."""
from datetime import datetime

import pytest

from app.agent.context_resolution import BINDING, RESULTS, project
from app.agent.state import initialize_state, mark_parsed
from app.services import semantic_task_parser as parser
from app.services.nl_parser import NaturalLanguageParseError
from app.services.session_memory import TTLSessionMemoryStore
from test_task_creation_idempotency import operation_factory  # noqa: F401

BASE = dict(intent="evaluate", date="2026-12-29", start_time="09:00", end_time="11:00",
            location="深圳", task_type="survey")
BOUND = dict(BASE, intent="recommend_task", task_id="A", current_task_id="A",
             current_task_version=2, last_recommendation_task_id="A",
             last_recommended_windows=[{"rank":1, "window_id":"old"}],
             search_id="old", search_revision=1, expected_version=2)


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("NL_PARSER_STRATEGY", "semantic_v2")
    monkeypatch.setenv("NL_PARSER_MODE", "hybrid")
    monkeypatch.setenv("SEMANTIC_V2_CONFIRM_CREATE", "true")


def turn(monkeypatch, ctx, query, action, intent="create_task", values=None, **extra):
    store = TTLSessionMemoryStore()
    store.set("s", ctx, user_id="u")
    frame = dict(action=action, intent=intent, values=values or {}, **extra)
    monkeypatch.setattr(parser, "_generate", lambda *args: frame)
    result = parser.parse_request(query, context=project(ctx), reference_time=datetime(2026,12,28))
    parser.save_context(store, session_id="s", user_id="u", query=query, intent=result.intent,
                        parsed=result.parsed, metadata=result.semantic_validation)
    return result, store.get("s", user_id="u") or {}


@pytest.mark.parametrize("action", ["new", "reset"])
@pytest.mark.parametrize("old", [BOUND, dict(BASE, intent="create_task", pending_task_intent="create_task",
                                             _pending_fields=["location"])])
def test_new_boundary(monkeypatch, action, old):
    result, state = turn(monkeypatch, old, "天津", action, values={"place":"天津"})
    assert not state.keys() & (BINDING | RESULTS | {"date","task_type","start_time","end_time"})
    assert state["location"] == "天津"
    assert set(result.semantic_validation["missing_fields"]) == {"date","task_type","start_time","end_time"}


def test_copy_and_sources(monkeypatch):
    result, state = turn(monkeypatch, BOUND, "另建天津任务，只沿用日期", "copy",
                         values={"place":"天津"}, inherit_fields=["date"])
    assert state["date"] == BASE["date"] and "task_type" not in state
    assert not state.keys() & (BINDING | RESULTS)
    agent = mark_parsed(initialize_state("天津"), intent=result.intent, parsed=result.parsed,
                        missing_fields=result.semantic_validation["missing_fields"],
                        parser_metadata=result.semantic_validation)
    assert agent.confirmed_fields == {"location"}


@pytest.mark.parametrize("key", sorted(BINDING | RESULTS))
def test_protected_fields(monkeypatch, key):
    with pytest.raises(NaturalLanguageParseError):
        turn(monkeypatch, BOUND, "复制", "copy", inherit_fields=[key])


def test_confirm_once_and_cancel(monkeypatch):
    _, draft = turn(monkeypatch, BOUND, "天津", "reset", values={"place":"天津"})
    result, pending = turn(monkeypatch, draft, "明天9点到11点测绘", "fill",
                          values=dict(day=BASE["date"], start="09:00", end="11:00", kind="survey"))
    assert result.semantic_validation["missing_fields"] == ["confirmation"]
    assert pending["waiting_confirmation"]
    result, ready = turn(monkeypatch, pending, "确认创建", "confirm")
    assert result.parsed["location"] == "天津" and not result.semantic_validation["missing_fields"]
    result, _ = turn(monkeypatch, ready, "确认创建", "confirm")
    assert result.semantic_validation["missing_fields"]
    _, cancelled = turn(monkeypatch, pending, "放弃", "cancel", None)
    assert not cancelled


def test_clear_no_default_refill(monkeypatch):
    result, draft = turn(monkeypatch, BASE, "类型还没确定", "modify", "evaluate", clear_fields=["task_type"])
    assert "task_type" not in draft and "task_type" in result.semantic_validation["missing_fields"]


def test_window_must_match_owner(monkeypatch):
    ctx = dict(BOUND, last_recommendation_task_id="B")
    result, _ = turn(monkeypatch, ctx, "第一个窗口", "task", "select_task_window", {"rank":1})
    assert not result.parsed.get("task_id") and result.semantic_validation["missing_fields"]


def test_legacy_pending_import():
    ctx = project(dict(BOUND, _semantic_pending={"intent":"create_task","parsed":{"location":"天津"},
                                               "missing_fields":["date"]}))
    assert not ctx.keys() & (BINDING | RESULTS)


def test_side_question_and_rejected_frame(monkeypatch):
    _, ctx = turn(monkeypatch, BOUND, "无人机报备流程", "new", "knowledge")
    assert ctx == BOUND
    with pytest.raises(NaturalLanguageParseError):
        turn(monkeypatch, ctx, "错误协议", "invent")
    with pytest.raises(NaturalLanguageParseError):
        turn(monkeypatch, ctx, "伪造", "task", "recommend_task", task_id="other")


def test_copy_wins_over_search_followup(monkeypatch):
    from app.services.task_orchestrator import _parse_task_query
    frame = dict(action="copy", intent="create_task", copy_scope="all", values={"place":"天津"})
    monkeypatch.setattr(parser, "_generate", lambda *args: frame)
    parsed = _parse_task_query("把这个任务复制一份到天津", context=BOUND)
    assert parsed.intent == "create_task"
    assert parsed.parsed["location"] == "天津"
    assert not parsed.parsed.keys() & (BINDING | RESULTS)


def test_resume_only_with_search_context(monkeypatch):
    result, _ = turn(monkeypatch, {}, "继续", "resume_search", "recommend_task")
    assert result.semantic_validation["missing_fields"]
    result, _ = turn(monkeypatch, BOUND, "继续", "resume_search", "recommend_task")
    assert result.parsed["search_id"] == "old"
    assert result.semantic_validation["action"] == "resume_search"


def test_ambiguous_no_mutation(monkeypatch):
    result, ctx = turn(monkeypatch, BOUND, "之前那个", "clarify", None)
    assert result.semantic_validation["missing_fields"] and not ctx.keys() & (RESULTS | BINDING)
    assert ctx["location"] == BOUND["location"]


def test_implicit_duplicate_requires_confirmation_even_if_draft_guard_disabled(monkeypatch):
    monkeypatch.setenv("SEMANTIC_V2_CONFIRM_CREATE", "false")
    result, ctx = turn(monkeypatch, BOUND, "重新创建一个任务，然后继续", "copy", copy_scope="all")
    assert result.semantic_validation["missing_fields"] == ["confirmation"]
    assert not ctx.keys() & (RESULTS | BINDING)


def test_explicit_clear_survives_next_modification(monkeypatch):
    _, draft = turn(monkeypatch, BASE, "类型先不定", "modify", "evaluate", clear_fields=["task_type"])
    result, _ = turn(monkeypatch, draft, "天津呢", "modify", "evaluate", {"place":"天津"})
    assert result.semantic_validation["missing_fields"] == ["task_type"]


def test_no_model_generated_identity(monkeypatch):
    result, _ = turn(monkeypatch, {}, "评估广州的任务", "switch", "evaluate_task", {"place":"广州"})
    assert result.semantic_validation["lookup"]["filters"] == {"text":"广州"}
    result, _ = turn(monkeypatch, BOUND, "评估广州的任务", "switch", "evaluate_task", {"place":"深圳"})
    assert "lookup" not in result.semantic_validation


def test_untrusted_transport_cannot_fall_back(monkeypatch):
    from app.services.task_orchestrator import _parse_task_query
    def timeout(*args):
        raise TimeoutError
    monkeypatch.setattr(parser, "_generate", timeout)
    with pytest.raises(NaturalLanguageParseError) as exc:
        _parse_task_query("天津", context=BOUND)
    assert exc.value.semantic_validation["error_kind"] == "transport"


def test_cross_task_resolution_cannot_implicitly_evaluate(operation_factory, monkeypatch):
    from test_task_reference import seed, ask
    from app.db.models import MissionTask
    from app.services.task_orchestrator import session_memory_store
    seed(operation_factory, monkeypatch, "深圳", "深圳", "广州")
    monkeypatch.setenv("NL_PARSER_STRATEGY", "semantic_v2")
    session_memory_store.set("ref", dict(BOUND, current_task_id="2", task_id="2"), user_id="owner")
    frame = dict(action="switch", intent="evaluate_task", values={"place":"深圳"})
    monkeypatch.setattr(parser, "_generate", lambda *args: frame)
    result = ask(operation_factory, "切换到深圳任务")
    assert result.success and result.intent == "view_task"
    state = session_memory_store.get("ref", user_id="owner")
    assert state["current_task_id"] == "1" and not RESULTS.intersection(state)
    with operation_factory() as db:
        assert db.get(MissionTask,"1").version == 1
