"""Semantic v2. The model proposes operations; only the application owns task identities."""
import os
import re
from copy import deepcopy
from uuid import uuid4

from app.services import semantic_assembly as assembly
from app.agent import knowledge_context as knowledge
from app.services import semantic_parser_core as core

FIELDS = core.COMMON | {"candidate_locations", "locations", "scan_hours", "min_window_hours"}
BINDING = {"current_task_id", "task_id", "current_task_version", "current_task_title"}
RESULTS = {"last_recommended_windows", "last_recommendation_task_id", "selected_window_rank",
           "search_id", "search_revision", "expected_version"}
EXTRA = {"inherit_fields", "clear_fields", "reference", "created_date", "copy_scope"}
PROMPT = core.PROMPT.replace("创建任务一律new", "创建任务根据上下文选择动作") + """
V2规则优先。判断一个动作，values只写本轮新提供的值，不抄历史。intent或previous_intent是最近请求。
new=独立请求；fill=补充待补字段；modify=沿用当前请求修改条件，省略追问也保留最近意图；
reset=放弃旧请求并重新开始，绝不因新地点能补旧草稿而判fill；cancel=只放弃当前草稿，不取消数据库任务。
copy=在原条件上另建任务（包括其他不变、相同安排、沿用部分参数），必须在inherit_fields列出明确沿用的所有业务字段英文名，排除本次覆盖项。时间段=start_time和end_time。其余动作inherit_fields=[]。
明确撤销某个值用modify和clear_fields，时间未定要清空起止两个字段。语义矛盾或引用不明用clarify。不要把否定重建理解为重建。
task=操作已绑定任务；switch=按地点/类型/日期检索已有任务并操作，用evaluate_task等，检索条件写在values，创建日单独放created_date。仅查看已有记录或切换任务用switch且intent=null。无明确目标则clarify。
一般“查一下某天某地的巡检任务”未明确历史记录时按evaluate处理，明确查已创建的任务才检索。知识插问用new knowledge。
最近的上一轮一律用active_request。previous_request仅限copy且context.previous_request存在时明确复制更早请求。其余reference=null。confirm仅用于已有待确认摘要且用户明确同意原样创建。
无当前请求时单独说继续需clarify。不要输出任务ID或版本。
补充协议：
- 用户要查某日某地某类任务，缺少已建、找回等历史标志时，按普通evaluate请求，下一轮换城市或类型为modify。明确评估某地已有任务、评估某地的任务且没有日期时用switch。
- 另建相同计划、复制、照原安排都必须intent=create_task，action=copy，copy_scope=all。只沿用部分条件用copy_scope=selected，inherit_fields只列点名的字段（只保留日期填date，时间段只填start_time和end_time，不自动带上任务类型）。
- 有search_id，且仅继续本次备选搜索、授权更换地点或提供备选城市时用resume_search。切换已有任务用switch，创建或复制决不能续搜。
- 放弃后另起请求用reset和新intent，values保留新条件。新的天气查询用evaluate。只放弃不提新请求才用cancel。
- 上一轮是评估也能复制成新任务。只要新建时提到复用某项条件，就用copy，不用new。沿用一个字段只填一个inherit_fields。另一个城市也做一份同样安排属于创建副本，不延续评估。
- 没有要求复制或保留条件时，重新开始必须reset，未提供具体条件也可reset create_task。单纯定位已有任务时intent=null，不自行增加评估动作。
"""


def output_schema():
    schema = core.output_schema()
    props = schema["properties"]
    props["action"]["enum"] += ["fill", "reset", "cancel", "copy", "switch", "confirm", "resume_search"]
    for key in ("inherit_fields", "clear_fields"):
        props[key] = {"type": "array", "items": {"type": "string", "enum": sorted(FIELDS)}}
    props["copy_scope"] = {"enum": [None, "all", "selected"]}
    props["reference"] = {"enum": [None, "active_request", "previous_request"]}
    props["created_date"] = props["values"]["properties"]["day"]
    if knowledge.enabled():
        knowledge.extend(schema)
    return schema


def project(record):
    # Import only the current draft from legacy records. Never bind a pending creation to an old ID.
    pending = record.get("_semantic_pending") or record.get("pending_task")
    if pending:
        ctx = dict(pending.get("parsed") or {})
        ctx.update(intent=pending["intent"], pending_task_intent=pending["intent"],
                   _pending_fields=pending.get("missing_fields", []))
        if ctx["intent"] == "create_task":
            for key in BINDING | RESULTS:
                ctx.pop(key, None)
    else:
        ctx = dict(record.get("_semantic_state", record))
    if record.get("_task_candidates"):
        ctx["ambiguous_task"] = True
    allowed = FIELDS | BINDING | RESULTS | {"intent", "pending_task_intent", "_pending_fields",
              "_request_fields", "previous_request", "waiting_confirmation", "request_id", "ambiguous_task",
              "_cleared_fields"}
    if knowledge.enabled():
        for key in (knowledge.KEY, knowledge.FOCUS):
            if key in record:
                ctx[key] = record[key]
                allowed.add(key)
    return {k: deepcopy(v) for k, v in ctx.items() if k in allowed}


def transition(raw, query, context, diagnostics):
    if not isinstance(raw, dict):
        raise ValueError("Invalid frame")
    action = raw.get("action")
    intent = raw.get("intent")
    info = diagnostics["transition"] = {"raw_action": action}
    diagnostics["effective_action"] = action

    def ask(message, reason="ambiguous"):
        info.update(clarification_message=message, clarification_reason=reason, preserve=True)
        return {"intent": None, "missing_fields": ["intent"]}, {}, "clarify"

    extra = EXTRA | knowledge.OPTIONS.keys() if knowledge.enabled() else EXTRA
    frame = {k: v for k, v in raw.items() if k not in extra}
    if raw.get("copy_scope") not in (None, "all", "selected"):
        raise ValueError("Invalid copy scope")
    if raw.get("created_date") and action != "switch":
        raise ValueError("Unexpected historical filter")
    if action not in output_schema()["properties"]["action"]["enum"]:
        raise ValueError("Invalid action")
    frame["action"] = "new"
    assembly.validate_frame(frame)
    values = frame["values"]
    supplied = {core.SLOT_MAP[k] for k, v in values.items() if v not in (None, "", [], "null", "undecided")}
    for key in ("inherit_fields", "clear_fields"):
        if not isinstance(raw.get(key, []), list) or not set(raw.get(key, [])) <= FIELDS:
            raise ValueError("Untrusted field operation")
    inherit = set(raw.get("inherit_fields", []))
    clear = set(raw.get("clear_fields", []))
    if (clear & (supplied | inherit) or (inherit and action != "copy")
            or (clear and action not in {"modify", "fill"}) or raw.get("reference") not in
            (None, "active_request", "previous_request")):
        return ask("请明确需要保留和清除哪些条件。")
    if knowledge.enabled():
        decision = knowledge.resolve(raw, query, context, info, diagnostics, ask)
        if decision is not None:
            return decision
    if action == "resume_search":
        if (not context.get("search_id") or context.get("intent") not in {"recommend","recommend_task","compare_task"}
                or supplied - {"location", "candidate_locations", "locations"}):
            return ask("当前没有可以继续的搜索，请重新说明推荐条件。")
        info["resume_search"] = True
        return ask("请明确是否继续备选搜索或提供候选地点。", "resume")
    if action == "reset" and not intent and not supplied:
        return ask("已结束原请求。请说明新任务的地点、日期、时段和类型。", "cancel")
    if action == "cancel":
        if supplied:
            return ask("请确认是放弃当前请求还是修改条件。")
        return ask("已结束当前请求，原任务单未删除。", "cancel")
    if action in {"clarify", "irrelevant", "unsupported"}:
        if action == "clarify":
            info["suspend_selection"] = True
        return ask("请说明要处理的任务、地点或希望修改的条件。")
    if action == "switch":
        from datetime import date
        if intent not in (core.TASK_ACTIONS - {"select_task_window", "compare_task"}) | {None}:
            return ask("请明确要查询的任务及操作。")
        if supplied - {"location", "date", "task_type"}:
            return ask("请先指定一条任务，再修改条件。")
        filters = {name: values[k] for k, name in (("place","text"), ("kind","task_type"), ("day","task_date"))
                   if values.get(k) not in (None, "null", "undecided")}
        if raw.get("created_date"):
            filters["created_date"] = raw["created_date"]
        for key in ("created_date", "task_date"):
            if key in filters:
                date.fromisoformat(filters[key])
        if not filters or ("text" in filters and filters["text"] not in query):
            return ask("请提供任务地点、日期或类型，以便定位任务。")
        info["lookup"] = {"intent": intent or "view_task", "filters": filters}
        return ask("请确认目标任务。", "lookup")
    old = context
    if raw.get("reference") == "previous_request" and old.get("previous_request") and action != "reset":
        if action != "copy":
            return ask("请明确要引用哪一份任务。")
        old = old["previous_request"]
    draft = old.get("pending_task_intent")
    active = draft or old.get("intent")
    if action == "confirm":
        if not old.get("waiting_confirmation") or supplied or active != "create_task" or intent not in (None, active):
            return ask("没有可直接确认的创建草稿，请核对条件。")
        intent = active
    if action in {"fill", "modify", "retry"}:
        intent = intent or active
        if not active or (action == "fill" and draft != intent):
            return ask("请明确要继续的请求和条件。")
    if action == "copy" and raw.get("copy_scope") == "all":
        inherit = (old.keys() & core.COMMON) - supplied
    if action == "copy" and (not active or intent != "create_task" or not inherit):
        return ask("请说明新任务要沿用哪些条件。")
    if intent == "create_task" and action in {"modify", "fill", "retry"} and draft != intent:
        return ask("请明确是另建任务还是操作原任务。")
    if action == "task" and intent not in core.TASK_ACTIONS:
        return ask("请说明对已有任务执行什么操作。")
    if intent in core.TASK_ACTIONS:
        if supplied & core.COMMON or context.get("ambiguous_task"):
            return ask("请先定位需要操作的任务，或明确说明新任务参数。")
        tid = old.get("current_task_id") or old.get("task_id")
        ids = re.findall(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", query.lower())
        if ids and set(ids) != {tid}:
            return ask("任务编号与当前绑定不一致，请重新定位任务。")
        if action not in {"task", "retry", "modify", "fill"} or not tid or draft == "create_task":
            return ask("当前请求未绑定任务，请先指定任务地点或任务单。")
        if intent == "select_task_window" and (not old.get("last_recommended_windows")
                or old.get("last_recommendation_task_id") != tid):
            return ask("当前任务没有有效推荐窗口，请先推荐窗口。")
    if not intent:
        return ask("请说明要执行的操作。")
    fields = assembly.allowed(intent)
    if not (inherit | clear) <= fields or not inherit <= old.keys():
        return ask("原请求中没有可沿用的对应条件，请补充。")
    if action == "copy":
        ctx = {k: old[k] for k in inherit}
    elif action in {"reset", "new"}:
        ctx = {}
    else:
        ctx = {k: v for k, v in old.items() if k not in clear}
    if intent not in core.TASK_ACTIONS:
        for k in BINDING | RESULTS:
            ctx.pop(k, None)
    # Do not pass a pending intent to the legacy new->modify heuristic.
    ctx.pop("pending_task_intent", None)
    frame.update(intent=intent, action={"copy":"modify", "fill":"modify", "confirm":"modify",
                                        "reset":"new"}.get(action, action))
    parsed, sources, status = assembly.assemble(frame, query, ctx, diagnostics=diagnostics)
    diagnostics["effective_action"] = action
    if parsed["intent"] != intent:
        return ask("请确认本轮要执行的操作。")
    if action in {"modify", "fill", "retry"}:
        clear.update((set(old.get("_cleared_fields", [])) & fields) - supplied)
    for k in clear:
        parsed.pop(k, None)
        sources.pop(k, None)
        if k not in parsed["missing_fields"]:
            parsed["missing_fields"].append(k)
    inherited = sorted(k for k, src in sources.items() if src == "context")
    # A clone with no new business values cannot be distinguished from
    # accidental reuse by checking required fields or the action alone.
    unchanged_copy = action == "copy" and not any(
        sources.get(k) == "query" and parsed.get(k) != old.get(k) for k in core.COMMON
    )
    guard_draft = (action in {"modify", "fill", "retry"} and inherited
                   and os.getenv("SEMANTIC_V2_CONFIRM_CREATE", "true").lower() == "true")
    if intent == "create_task" and not parsed["missing_fields"] and (unchanged_copy or guard_draft):
        parsed["missing_fields"].append("confirmation")
        kind = {"survey": "测绘", "inspection": "巡检", "cruise": "巡航", "hover": "悬停"}[parsed["task_type"]]
        info.update(clarification_reason="confirmation", clarification_message=(
            f"请确认创建{parsed['location']} {parsed['date']} {parsed['start_time']}—{parsed['end_time']}的{kind}任务。"))
    info.update(inherited_fields=inherited, explicitly_cleared=sorted(clear),
                cleared_fields=sorted(clear | ((old.keys() & FIELDS) - parsed.keys())),
                invalidated_fields=sorted((context.keys() & (BINDING | RESULTS)) - ctx.keys()))
    return parsed, sources, "needs_clarification" if parsed["missing_fields"] else status


def save(store, session_id, user_id, query, intent, parsed, meta):
    if knowledge.enabled() and (intent == "knowledge" or meta.get("cancel_domain")):
        return knowledge.save_side(store, session_id, user_id, query, parsed, meta)
    if intent == "knowledge":
        return
    action = meta.get("action")
    if meta.get("clarification_reason") == "cancel":
        store.delete(session_id, user_id=user_id)
        return
    if meta.get("suspend_selection"):
        current = store.get(session_id, user_id=user_id) or {}
        if current.keys() & (RESULTS | {"waiting_confirmation"}):
            suspended = project(current)
            for key in RESULTS | BINDING | {"waiting_confirmation"}:
                suspended.pop(key, None)
            suspended["clarification_reason"] = "ambiguous"
            store.set(session_id, suspended, user_id=user_id, title=query[:80])
        return
    if meta.get("preserve") or intent == "unknown":
        return
    old = project(store.get(session_id, user_id=user_id) or {})
    fresh = action in {"reset", "new", "copy"} or meta.get("task_binding")
    rid = meta.setdefault("request_id", uuid4().hex if fresh else old.get("request_id") or uuid4().hex)
    state = {"request_id": rid, "intent": intent, "_field_sources": meta.get("field_sources", {})}
    if fresh and old.get("request_id") != rid and old.get("intent") and not old.get("pending_task_intent"):
        state["previous_request"] = {k:v for k,v in old.items() if k in FIELDS | {"intent"}}
    elif old.get("previous_request"):
        state["previous_request"] = old["previous_request"]
    if intent in core.TASK_ACTIONS and not fresh:
        state.update({k:v for k,v in old.items() if k in FIELDS | BINDING})
    state.update({k:v for k,v in parsed.items() if k in FIELDS | BINDING | RESULTS})
    if state.get("task_id"):
        state["current_task_id"] = state["task_id"]
    if meta.get("missing_fields"):
        state.update(pending_task_intent=intent, _pending_fields=meta["missing_fields"])
        if meta.get("explicitly_cleared"):
            state["_cleared_fields"] = meta["explicitly_cleared"]
        if meta.get("clarification_reason") == "confirmation":
            state["waiting_confirmation"] = True
    state["_request_fields"] = sorted(parsed.keys() & FIELDS)
    if knowledge.enabled() and knowledge.KEY in old:
        state[knowledge.KEY] = old[knowledge.KEY]
        state[knowledge.FOCUS] = {"active": "flight", "awaiting": "flight" if meta.get("missing_fields") else None}
    store.set(session_id, state, user_id=user_id, title=query[:80])
