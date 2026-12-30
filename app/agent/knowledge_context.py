"""Session-scoped knowledge requests, separate from flight drafts and write permissions."""
import os
from uuid import uuid4

from app.services import semantic_assembly

KEY = "knowledge_context"
FOCUS = "dialogue_focus"
OPTIONS = {
    "location_scope": ["general", "local", "explicit", "task_location", "ambiguous"],
    "target": ["flight", "knowledge", "both", "ambiguous"],
    "topic_mode": ["new", "reuse", "change"],
}
PROMPT = """
多业务协议优先：context 顶层是飞行请求，knowledge_context 是独立知识问题，dialogue_focus.awaiting 是最近追问对象。
target 仅在用户明确点名业务对象时填 flight 或 knowledge，单独城市填 null。两者都要用 both，无法确定用 ambiguous。
知识问题 intent=knowledge。location_scope 必填：本地、这里、当地等依赖地域却没有具体城市为 local，place=null；
指定城市为 explicit，place 仅填本轮城市；明确引用任务地点为 task_location；通用问题 general；不明为 ambiguous。
topic_mode 必填：独立知识问题 new；补充城市或只换城市 reuse，action=fill或modify；同一城市改问另一主题 change。
若最近追问知识城市，单独城市回答必须 knowledge+fill+reuse，不要填飞行草稿。已查某地政策后“广州呢”沿用知识主题。
明确指定飞行地点才切回飞行。只取消某一业务用 cancel 和对应 target，明确全部取消才用 both。
不要把知识问题里的确认当作创建任务确认。涉及多种可能操作时 clarify。"""


def enabled():
    return os.getenv("KNOWLEDGE_CONTEXT_ENABLED", "true").lower() in {"true", "1"}


def extend(schema):
    for key, choices in OPTIONS.items():
        schema["properties"][key] = {"enum": [None, *choices]}


def resolve(raw, query, ctx, info, diagnostics, ask):
    """Return a knowledge/clarification frame, or None to use the flight transition."""
    for key, choices in OPTIONS.items():
        if raw.get(key) is not None and raw[key] not in choices:
            raise ValueError("Invalid dialogue option")
    old = ctx.get(KEY) or {}
    focus = ctx.get(FOCUS) or {}
    target, action = raw.get("target"), raw["action"]
    info["domain"] = "flight"
    if action == "cancel":
        domain = target or focus.get("active") or "flight"
        if domain == "ambiguous":
            return ask("请说明要取消知识查询还是飞行请求。")
        info["cancel_domain"] = domain
        return ask("已结束指定请求，原任务单未删除。", "cancel")
    if target in {"both", "ambiguous"}:
        return ask("请分别说明飞行任务和知识查询的条件。", "domain")
    if old and action in {"confirm", "resume_search", "task", "retry"} and focus.get("active") == "knowledge" and target != "flight":
        return ask("请明确要继续飞行任务还是知识查询。", "domain")
    values = raw["values"]
    place = values.get("place")
    only_place = bool(place) and all(v in (None, "", [], "null") for k,v in values.items() if k != "place")
    knowledge = raw.get("intent") == "knowledge"
    answering_city = (old and only_place and not target and action in {"modify", "fill"}
                      and focus.get("awaiting") == "knowledge")
    if old and only_place and not target and action in {"modify", "fill"}:
        if focus.get("awaiting") == "knowledge":
            knowledge = True
        elif focus.get("awaiting") == "flight" and "location" in ctx.get("_pending_fields", []):
            if knowledge and raw.get("topic_mode") != "new":
                return ask("这个地点用于飞行任务还是政策查询？", "domain")
        elif ctx.get("intent") and (not knowledge or raw.get("topic_mode") != "new"):
            return ask("这个地点用于飞行任务还是政策查询？", "domain")
    if not knowledge:
        if target == "knowledge" or (old and action == "clarify"):
            return ask("请明确要继续飞行任务还是知识查询。", "domain")
        return None
    if target == "flight" or action not in {"new","reset","modify","fill","retry"}:
        return ask("请明确要处理的业务。", "domain")
    info["domain"] = "knowledge"
    scope, mode = raw.get("location_scope"), raw.get("topic_mode")
    if answering_city:
        mode, scope = "reuse", "explicit"
    if mode in {"reuse","change"} and not old:
        return ask("请说明要查询的知识问题。", "domain")
    if not scope or scope == "ambiguous" or not mode:
        return ask("请明确查询主题和适用地区，或说明查询通用要求。", "domain")
    frame = dict(action="new", intent="knowledge", values=values, z_evidence=raw.get("z_evidence", {}))
    parsed, sources, status = semantic_assembly.assemble(frame, query, {}, diagnostics=diagnostics)
    diagnostics["effective_action"] = action
    if status != "ready":
        info["preserve"] = True
        return parsed, sources, status
    if mode == "reuse":
        for key in ("task_type", "as_of"):
            if key in old and key not in parsed:
                parsed[key], sources[key] = old[key], "context"
    if not parsed.get("city"):
        city = None
        if scope == "task_location":
            city = ctx.get("location")
        elif mode in {"reuse","change"} and scope == "general":
            city = old.get("city")
        if city:
            parsed["city"], sources["city"] = city, "context"
        elif scope != "general" or (mode == "reuse" and old.get("missing_city")):
            parsed["missing_fields"] = ["city"]
            status = "needs_clarification"
            info.update(clarification_reason="knowledge_city", clarification_message="请问您要查询哪个城市的相关规定？")
    topic = old["topic"] if mode == "reuse" else query
    if mode != "reuse" and sources.get("city") == "query":
        topic = topic.replace(parsed["city"], "", 1).strip()
    if not topic:
        return ask("请补充需要查询的主题。", "domain")
    info.update(retrieval_query=topic, location_scope=scope, topic_mode=mode,
                knowledge_id=old["id"] if mode == "reuse" else uuid4().hex,
                original_query=old["original_query"] if mode == "reuse" else query)
    diagnostics.update(state_commit=status=="ready", pending_allowed=status!="ready")
    return parsed, sources, status


def save_side(store, sid, uid, query, parsed, meta):
    """Patch only the addressed domain. Leave suspended flight data intact."""
    record = dict(store.get(sid, user_id=uid) or {})
    cancel = meta.get("cancel_domain")
    if cancel:
        if cancel == "both":
            store.delete(sid, user_id=uid)
            return
        if cancel == "knowledge":
            record.pop(KEY, None)
            record.pop(FOCUS, None)
        else:
            record = {KEY: record[KEY]} if KEY in record else {}
            if record:
                record[FOCUS] = {"active":"knowledge", "awaiting":"knowledge" if record[KEY]["missing_city"] else None}
    elif meta.get("retrieval_query"):
        missing = "city" in meta["missing_fields"]
        record[KEY] = dict(id=meta["knowledge_id"], original_query=meta["original_query"],
                           topic=meta["retrieval_query"], missing_city=missing,
                           **{k:parsed[k] for k in ("city","task_type","as_of") if k in parsed})
        record[FOCUS] = {"active":"knowledge", "awaiting":"knowledge" if missing else
                         ("flight" if record.get("_pending_fields") else None)}
        if record.pop("waiting_confirmation", None):
            record["_pending_fields"] = ["confirmation"]
            record[FOCUS]["awaiting"] = "knowledge" if missing else None
    else:
        return
    store.set(sid, record, user_id=uid, title=query[:80])
