"""Resolve explicit historical task actions before the ordinary business planner."""
import re
import time
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select

from app.db.models import MissionTask
from app.schemas.orchestrator import OrchestratorResponse
from app.services.mission_task_state import TERMINAL_MISSION_TASK_STATUSES
from app.utils.timezone import APP_TIMEZONE, now_in_app_timezone

ACTIONS = {
    "evaluate_task": r"重新评估|重评|风险评估|评估|重新测评|能不能飞|能否起飞|是否适飞|适不适合飞",
    "recommend_task": r"推荐(?:一下)?(?:执行|飞行|起飞)?(?:时间窗口|时间|时段|窗口)|找(?:一下)?(?:飞行)?窗口",
    "compare_task": r"(?:备选)?地点比选|比选(?:一下)?(?:备选)?地点|对比(?:一下)?备选地点",
    "preflight_check_task": r"(?:起飞|执行|飞行)前(?:检查|复核)",
}
KINDS = {"巡检": "inspection", "巡航": "cruise", "航测": "survey", "测绘": "survey", "悬停": "hover"}
DAYS = {"前天": -2, "昨天": -1, "今天": 0, "明天": 1, "后天": 2}
DAY = re.compile(r"(前天|昨天|今天|明天|后天|\d{4}-\d{2}-\d{2})(?:所)?(创建|新建|建|执行|飞行|计划执行)?")
CHOICE = re.compile(r"(?:选择?|就|要)?第?([一二三四五六七八九十]|\d{1,2})(?:个|张|项|条)?(?:任务单?)?(?:#([a-f0-9]{12}))?")
PENDING = "_task_candidates"


def search_owned(db, user_id, filters):
    """Return only a bounded, owner-scoped projection. Never use admin visibility."""
    task = MissionTask
    stmt = select(task).where(task.user_id == user_id)
    for key in ("id", "task_type", "task_date"):
        if key in filters:
            stmt = stmt.where(getattr(task, key) == filters[key])
    if "created_date" in filters:
        day = datetime.fromisoformat(filters["created_date"]).replace(tzinfo=APP_TIMEZONE)
        start = day.astimezone(timezone.utc).replace(tzinfo=None)
        stmt = stmt.where(task.created_at >= start, task.created_at < start + timedelta(days=1))
    if "text" in filters:
        term = filters["text"]
        stmt = stmt.where(task.location_text.contains(term, autoescape=True)
                          | task.title.contains(term, autoescape=True))
    if filters.get("unfinished"):
        stmt = stmt.where(task.status.not_in([s.value for s in TERMINAL_MISSION_TASK_STATUSES]))
    # One extra row detects overflow without treating the first page as a unique match.
    rows = db.scalars(stmt.order_by(task.created_at.desc(), task.id).limit(6)).all()
    return [{"id": row.id, "version": row.version, "title": row.title, "status": row.status,
             "location": row.location_text, "date": row.task_date, "start": row.start_time,
             "end": row.end_time, "task_type": row.task_type} for row in rows]


def parse_reference(text):
    """Only consume a single explicit operation. Unrecognised qualifiers are never discarded."""
    if len(text) > 200 or "任务" not in text or re.search(r"不要|不用|无需|别|取消|修改|改到|改成|删除|新建一|创建一|然后|并且|如何|怎么", text):
        return None
    matches = [(intent, m) for intent, pattern in ACTIONS.items() for m in re.finditer(pattern, text)]
    if len(matches) != 1 or text.count("任务") != 1:
        return None
    intent, match = matches[0]
    rest = text[:match.start()] + text[match.end():]
    rest = re.sub(r"^(?:帮我|请)?(?:看看|看一下)", "", rest)
    rest = re.sub(r"任务单?(?:编号)?([a-fA-F0-9]{32})$", r"\1任务", rest)
    rest = re.sub(r"^(?:请|麻烦|帮我|给我|再|对|把|给|为|一下|将)+", "", rest)
    rest = re.sub(r"任务单?(?:重新|进行|做|的|一下|，|,|帮我|再|能否|吧|吗|给我|请)*$", "", rest)
    if re.search(r"新建|创建|建立|建一", DAY.sub("", rest)):
        return None
    if "任务" in rest or rest in ("", "这张", "该", "这个", "这项", "当前", "当前的", "本次", "本"):
        return None
    filters = {}
    if re.fullmatch(r"(?:编号|ID|id)?[a-fA-F0-9]{32}", rest):
        return intent, {"id": rest[-32:].lower()}
    if "上次" in rest or "最近" in rest:
        filters["confirm"] = True
        rest = rest.replace("最近", "")
    day = DAY.search(rest)
    if day:
        word, role = day.groups()
        if word in DAYS:
            value = now_in_app_timezone().date() + timedelta(days=DAYS[word])
        else:
            value = date.fromisoformat(word)
        filters["created_date" if role in ("创建", "建", "新建") else "task_date"] = value.isoformat()
        rest = rest[:day.start()] + rest[day.end():]
    if "未完成" in rest:
        filters["unfinished"] = True
        rest = rest.replace("未完成", "")
    for name, kind in KINDS.items():
        if name in rest:
            filters["task_type"] = kind
            rest = rest.replace(name, "", 1)
            break
    rest = re.sub(r"^(?:之前|历史|上次|那张|那个|那项|的|我)+", "", rest).rstrip("的")
    if rest:
        if not rest.strip("“”《》"):
            return None
        filters["text"] = rest.strip("“”《》")
    return (intent, filters) if filters else None


def unsafe_inheritance(query, parsed):
    """Reject unresolved references even if the model returned an existing task action."""
    if parsed.intent not in ACTIONS.keys() | {"select_task_window"} or not parsed.parsed.get("task_id"):
        return False
    if "任务" not in query:
        return False
    explicit = re.search(r"[a-fA-F0-9]{32}", query)
    if explicit:
        return explicit[0].lower() != parsed.parsed["task_id"]
    if re.search(r"不要|不用|无需|取消|删除|修改|改到|改成|新建|创建|上次|昨天|之前|另一个|那张|那个", query):
        return True
    if re.search(r"(?:这[个张项]|本次|当前的?|该|本)任务", query):
        return False
    prefix = query.split("任务", 1)[0]
    prefix = re.sub(r"请|帮我|麻烦|重新|再|对|一下|重评|评估|推荐|为|给|起飞前检查|执行前复核|比选|选择|选定|把|查询|看看|的", "", prefix)
    return bool(prefix.strip())


def resolve(query, cached, store, execution, session_id, *, structured=None):
    from app.agent.business_routes import get_business_route
    from app.agent.executor import ToolExecutor
    from app.agent.guardrail import check_input_guardrail
    from app.agent.state import initialize_state
    from app.services.nl_parser import ParsedTaskRequest
    from app.services.run_observability import current_observation
    from app.services.semantic_task_parser import CONTRACT, enabled, v2_enabled

    text = re.sub(r"\s+", "", query).rstrip("。！？!?")
    pending = cached.get(PENDING)
    choice = CHOICE.fullmatch(text)
    user_id = execution.user_id
    intent = "unknown"

    def reply(message, *, options=None, error=None, page="/tasks"):
        fallback = {"message": message, "page": page}
        if options:
            fallback["task_choices"] = options
        if error:
            fallback["error_code"] = error
        return OrchestratorResponse(success=False, user_id=user_id, session_id=session_id,
            intent=intent, target_endpoint="/agent/query", parsed={}, parser_source="rule",
            message=message, fallback=fallback, agent_runtime={"mode": "loop", "fallback_used": False,
            "status": "failed" if error else "needs_clarification"})

    if re.fullmatch(r"(?:请|帮我|我想|查询|查看|打开|看看|查一下|我的|所有|一下)*(?:历史对话|对话历史|聊天记录|历史记录)(?:列表)?", text):
        return reply("请在历史记录页筛选和查看对话。", page="/history")
    if (re.fullmatch(r"(?:请|帮我|我想|查询|查看|打开|看看|查一下|我的|所有|一下|当前|这个|的)*任务单?(?:列表|详情|明细)?", text)
            or re.fullmatch(r"(?:帮我)?(?:查看|查询|打开|看看|查一下).{0,40}任务单?(?:列表|详情|明细)", text)
            or re.fullmatch(r"我.{0,15}(?:有哪些|创建过哪些|创建了哪些)任务单?", text)):

        return reply("请在任务单页面浏览和查看详情。")
    selected = None
    from app.agent import knowledge_context
    if (v2_enabled() and knowledge_context.enabled() and pending and choice and not choice[2]
            and "任务" not in text and (cached.get(knowledge_context.FOCUS) or {}).get("active") == "knowledge"):
        return reply("请明确选择候选任务还是继续知识查询。", options=pending)
    if v2_enabled() and pending and cached.get("last_recommended_windows") and choice and not choice[2] and "任务" not in text:
        return reply("请明确选择候选任务还是推荐窗口。", options=pending)
    if structured:
        intent, filters = structured
    elif choice and (pending or choice[2] or "任务" in text):
        if not pending or time.time() >= pending["expires"] or (choice[2] and choice[2] != pending["batch"]):
            return reply("任务候选已失效，请重新描述要处理的任务。")
        intent = pending["intent"]
        rank = int(choice[1]) if choice[1].isdigit() else "一二三四五六七八九十".index(choice[1]) + 1
        if not 1 <= rank <= len(pending["items"]):
            return reply("请按候选任务的有效序号选择。", options=pending)
        selected = pending["items"][rank - 1]
        filters = {"id": selected["id"]}
    else:
        try:
            if v2_enabled():
                return None
            parsed = parse_reference(text)
        except ValueError:
            return reply("任务日期无效，请核对日期。")
        if not parsed:
            if pending and re.search(r"^(?:选|第|就|要|[一二三四五六七八九十\d])", text) and "窗口" not in text:
                return reply("请单独回复任务序号，或重新描述完整操作。", options=pending)
            return None
        intent, filters = parsed
        if "id" in filters and not enabled():
            # The legacy rule parser already validates explicit IDs and owns its retry context.
            return None

    if pending and session_id:
        # Consume the candidate batch before dispatch. A miss must not revive an old ordinal.
        store.set(session_id, {k: v for k, v in cached.items() if k != PENDING}, user_id=user_id)
    state = initialize_state(query, user_id=user_id, session_id=session_id)
    guard = check_input_guardrail(state)
    if not guard.allowed:
        return reply(guard.reason, error=guard.error_code)
    observation = current_observation()
    if observation:
        observation.emit("plan", tool_name="search_mission_tasks", metadata={"intent": intent})
    result = ToolExecutor().execute(tool_name="search_mission_tasks", tool_input=filters,
                                    state=state, context=execution)
    if not result.success:
        return reply("任务检索失败，未执行后续操作。", error=result.error_code or "TASK_SEARCH_FAILED")
    rows = result.data
    if selected and (not rows or rows[0]["version"] != selected["version"]):
        return reply("候选任务已变化，请重新检索后再操作。", error="TASK_VERSION_CONFLICT")
    if observation:
        observation.emit("state_update", metadata={"source": "task_search", "match_count_capped": len(rows),
                         "selected": selected is not None})
    if not rows:
        if structured and session_id:
            store.set(session_id, {"intent": "unknown"}, user_id=user_id, title=query[:80])
        return reply("没有匹配的任务。请核对地点、任务类型或日期后重新描述。")
    if len(rows) > 5:
        return reply("匹配超过五张任务单，请补充地点、类型或创建日期缩小范围。")
    row = rows[0]
    if len(rows) > 1 or filters.get("confirm") or ("text" in filters and filters["text"] not in (row["title"], row["location"])):
        if not session_id:
            return reply("需要确认任务，请使用带会话编号的对话重新查询。")
        options = {"intent": intent, "items": rows, "batch": uuid4().hex[:12], "expires": time.time() + 600}
        store.set(session_id, {**cached, PENDING: options}, user_id=user_id, title=query[:80])
        labels = [f"{n}. {r['title']}（{r['location']} {r['date']} {r['start']}）" for n, r in enumerate(rows, 1)]
        return reply("请确认任务，回复序号后继续原操作。\n" + "\n".join(labels), options=options)
    if row["status"] in {s.value for s in TERMINAL_MISSION_TASK_STATUSES}:
        return reply("该任务已经完成或取消，请在任务单页面查看。")
    if row["date"] and row["date"] < now_in_app_timezone().date().isoformat():
        return reply("任务计划日期已过，请先在任务单页面更新计划日期。")
    if (not selected and row["id"] == cached.get("current_task_id")
            and cached.get("current_task_version") not in (None, row["version"])):
        conflict = reply("当前任务已被修改，请核对后重新操作。", error="TASK_VERSION_CONFLICT")
        conflict.parsed["task_id"] = row["id"]
        return conflict
    # Changing the bound object must not itself trigger a versioned action.
    old_id = cached.get("current_task_id") or cached.get("task_id")
    changed_target = v2_enabled() and old_id is not None and old_id != row["id"]
    if intent == "view_task" or changed_target:
        if not session_id:
            return reply("请在同一会话中选择任务后继续。")
        store.set(session_id, {"intent": "view_task", "task_id": row["id"], "current_task_id": row["id"],
                               "current_task_version": row["version"], "location": row["location"],
                               "date": row["date"], "start_time": row["start"], "end_time": row["end"],
                               "task_type": row["task_type"]}, user_id=user_id, title=query[:80])
        return OrchestratorResponse(success=True, user_id=user_id, session_id=session_id, intent="view_task",
            target_endpoint="/agent/query", parsed={"task_id": row["id"]}, parser_source="semantic_v2",
            message=f"已定位任务：{row['title']}（{row['location']} {row['date']} {row['start']}）。"
                    "如需评估或推荐窗口，请说明要执行的操作。")
    metadata = {"contract": "semantic_v2" if v2_enabled() else CONTRACT, "action": "task", "status": "ready", "missing_fields": [],
                "requires_clarification": False, "field_sources": {"task_id": "task_search"},
                "task_binding": {"version": row["version"], "title": row["title"],
                                 "source": "candidate" if selected else "search"}}
    return ParsedTaskRequest(intent, get_business_route(intent).target_endpoint, {"task_id": row["id"]},
                             [], context_used=True, parser_source="rule", semantic_validation=metadata)
