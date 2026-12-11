"""Conservative, deterministic checks of model candidates before tool execution.

Only explicit rule extractions and trusted context are treated as references.
Uncovered language stays unverified; a model candidate is never its own oracle.
"""

import re
from datetime import datetime

from app.agent.business_routes import get_business_route
from app.rules.mission_profiles import normalize_task_type
from app.services import nl_parser as rules
from app.services.nl_parser import NaturalLanguageParseError, ParsedTaskRequest
from app.services.run_observability import current_observation


FIELDS = ("location", "locations", "date", "start_time", "end_time", "task_type", "task_id", "window_rank", "scan_hours")
LABELS = {"intent": "操作", "location": "地点", "locations": "候选地点", "date": "日期",
          "start_time": "开始时间", "end_time": "结束时间", "task_type": "任务类型",
          "task_id": "任务编号", "window_rank": "窗口序号", "scan_hours": "查询时长"}
NEGATION = re.compile(r"不是|不要|不在|不去|不做|不选|别选|别在|并非")
CHANGE = re.compile(r"改成|改为|换成|换为|而是")
LOCATION_PREFIXES = sorted(("地点是", "地点为", "地点", "改成", "改为", "改", "换成", "换为", "换", "在",
                            "评估一下", "评估", "比较", "对比", "帮我", "创建一个", "新建一个"), key=len, reverse=True)
LOCATION_SUFFIXES = sorted(("是否适合做", "适合做", "适合", "可以飞", "能飞", "做", "吗", "哪个更好", "哪个",
                            "其他条件", "其他", "条件", "日期不变", "日期", "不变"), key=len, reverse=True)
LOCATION_NOISE = re.compile(r"地点|时间|日期|条件|任务|其他|适合|评估|推荐|创建|是否|这个|那个|改成|不变|继续|确认|好的|知道|重试|没问题|可以|[?？:]|\d{2}:\d{2}")
MENTION = {
    "location": r"地点|地址|改成|改为|换成|换为|在|附近|那里",
    "locations": r"地点|地址|改成|改为|换成|换为|在|附近|那里",
    "date": r"日期|今天|明天|后天|明早|明晚|今晚|今早|明晨|周|星期|月|日|号|节|假期|过几天",
    "start_time": r"时间|时段|(?<!地)点|时|上午|下午|早上|晚上|凌晨|中午|[:：]",
    "end_time": r"时间|时段|(?<!地)点|时|上午|下午|早上|晚上|凌晨|中午|[:：]",
    "task_type": r"类型|巡|检|测绘|航测|悬停|拍摄|建模",
    "window_rank": r"第|窗口|选",
}
KEEP = {"date": r"日期不变", "start_time": r"(?:时间|时段)不变", "end_time": r"(?:时间|时段)不变",
        "location": r"地点不变", "locations": r"地点不变", "task_type": r"(?:任务类型|类型)不变"}


class SemanticConflictError(NaturalLanguageParseError):
    """Must propagate in hybrid mode; falling back would bypass clarification."""


def _canonical(field: str, value: object) -> object:
    if field in {"location", "locations"}:
        def place(item: object) -> str:
            return re.sub(r"\s+", "", str(item)).removesuffix("市")
        if isinstance(value, list):
            return sorted({place(item) for item in value})
        return place(value) if value is not None else None
    if field == "task_type" and isinstance(value, str):
        return normalize_task_type(value)
    if field in {"start_time", "end_time"} and isinstance(value, str):
        return ":".join(part.zfill(2) for part in value.split(":"))
    return value


def _positive_clauses(query: str) -> tuple[str, bool]:
    # Resolve a direct correction, rather than comparing against the negated value.
    text = re.sub(r"(?:不是|不要|并非)[^，,。；;]*?(?:而是|改成|改为|换成|换为)", "", query)
    text = re.sub(r"从[^，,。；;]*?(?:改成|改为|换成|换为)", "", text)
    clauses = re.split(r"[，,。；;]", text)
    positive = [part for part in clauses if not NEGATION.search(part)]
    resolved = any(CHANGE.search(p) or re.search(r"创建|新建|评估|推荐|复核|选择|选第|巡检|测绘|巡航|悬停", p) for p in positive)
    return "，".join(positive), bool(NEGATION.search(text)) and not resolved


def _locations(text: str) -> list[str]:
    result = []
    for candidate in rules._detect_locations(text):
        # Bound low-confidence residual text before trimming. Repeated optional
        # prefixes/suffixes must not cause regex backtracking on long inputs.
        if len(candidate) > 128:
            continue
        while True:
            previous = candidate
            for prefix in LOCATION_PREFIXES:
                if candidate.startswith(prefix):
                    candidate = candidate[len(prefix):]
                    break
            for suffix in LOCATION_SUFFIXES:
                if candidate.endswith(suffix):
                    candidate = candidate[:-len(suffix)]
                    break
            if candidate == previous:
                break
        candidate = candidate.strip("，,。！？?! ")
        if (candidate and candidate in text and not LOCATION_NOISE.search(candidate)
                and re.fullmatch(r"[\u4e00-\u9fffA-Za-z·]{2,24}", candidate)):
            result.append(candidate)
    return list(dict.fromkeys(result))


def recover_creation_location(query: str) -> dict | None:
    """Recover an omitted field from one literal primary place, never model city/context."""
    from app.services.recommendation_language import without_candidates
    text, unresolved_negation = _positive_clauses(rules._normalize_query(without_candidates(query)))
    if unresolved_negation or re.search(r"或者|或|还是|任选|任意|待定|不确定|哪里|某地", text):
        return None
    # Keep boundaries instead of joining the place to a trailing '的' when
    # date/time spans are removed (e.g. 深圳<date><time>的巡检任务).
    bounded = rules.DATE_PATTERN.sub("，", text)
    for pattern in rules.TIME_RANGE_PATTERNS:
        bounded = pattern.sub("，", bounded)
    for period in rules.PERIOD_WINDOWS:
        bounded = bounded.replace(period, "，")
    task_words = [word for words in rules.TASK_TYPE_KEYWORDS.values() for word in words]
    bounded = re.sub(r"的(?=(?:任务|无人机|低空|" + "|".join(map(re.escape, task_words)) + r"))", "，", bounded)
    locations = _locations(bounded)
    if (len(locations) != 1 or locations[0] not in query or locations[0].startswith("的")
            or locations[0] in {"当地", "本地", "这里", "那里", "这边", "那边", "附近", "普通", "简单", "重要", "测试", "快速", "日常", "未定", "默认地点"}
            or re.search(r"周末|个月|月底|月初|年底|年初|节假日|尽快|紧急|临时|每天|普通|简单|重要|快速", locations[0])):
        return None
    return {"field": "location", "value": locations[0], "source": "rule",
            "reason": "explicit_input_recovered", "evidence": locations[0]}


def _constraints(query: str, reference_time: datetime) -> tuple[dict, dict, set[str]]:
    text, negated = _positive_clauses(rules._normalize_query(query))
    expected, evidence, ambiguous = {}, {}, set()
    if negated:
        ambiguous.add("intent")
    locations = _locations(text)
    if locations:
        expected["locations"] = locations
        evidence["locations"] = "、".join(locations)
        if len(locations) == 1:
            expected["location"] = locations[0]
            evidence["location"] = locations[0]
    dates = {rules._detect_date(m[0], reference_time=reference_time): m[0] for m in rules.DATE_PATTERN.finditer(text)}
    if None in dates:
        ambiguous.add("date")
    dates.pop(None, None)
    if len(dates) == 1:
        expected["date"], evidence["date"] = next(iter(dates.items()))
    elif dates:
        ambiguous.add("date")
    ranges = []
    for pattern in rules.TIME_RANGE_PATTERNS:
        for match in pattern.finditer(text):
            # Do not interpret the separators of an ISO date as a clock range.
            if not re.search(r"[:点时]", match[0]):
                continue
            try:
                start, end = rules._detect_time_range(match[0])
                if start and end:
                    datetime.strptime(start, "%H:%M")
                    if end != "24:00":
                        datetime.strptime(end, "%H:%M")
            except (ValueError, TypeError):
                ambiguous.update(("start_time", "end_time"))
                continue
            if start and end:
                ranges.append((start, end, match[0]))
    if len({item[:2] for item in ranges}) == 1:
        start, end, quote = ranges[0]
        expected.update(start_time=start, end_time=end)
        evidence.update(start_time=quote, end_time=quote)
    elif ranges:
        ambiguous.update(("start_time", "end_time"))
    else:
        periods = [p for p in rules.PERIOD_WINDOWS if p in text]
        if len(periods) == 1 and not re.search(r"[一二三四五六七八九十\d]+点", text):
            start, end = rules.PERIOD_WINDOWS[periods[0]]
            expected.update(start_time=start, end_time=end)
            evidence.update(start_time=periods[0], end_time=periods[0])
    types = {kind: word for kind, words in rules.TASK_TYPE_KEYWORDS.items() for word in words if word in text}
    if len(types) == 1:
        expected["task_type"], evidence["task_type"] = next(iter(types.items()))
    elif types:
        ambiguous.add("task_type")
    mission = rules._detect_mission_task_intent(text)
    if re.search(r"选(?:择)?第[一二三四五六七八九十\d]+个?窗口", text):
        mission = "select_task_window"
    if mission:
        expected["intent"] = mission
    elif any(h in text for h in rules.KNOWLEDGE_HINTS):
        expected["intent"] = "knowledge"
    elif any(h in text for h in ("比较", "对比", "排序", "哪个", "先去哪")) or len(locations) > 1:
        expected["intent"] = "compare"
    elif rules._detect_scan_hours(text) or any(h in text for h in rules.RECOMMEND_HINTS):
        expected["intent"] = "recommend"
    elif any(h in text for h in (*rules.EVALUATE_HINTS, "评估", "适合", "能飞", "可以飞")):
        expected["intent"] = "evaluate"
    if "intent" in expected:
        evidence["intent"] = text
    task_id = rules.TASK_ID_PATTERN.search(text)
    if task_id:
        expected["task_id"] = task_id["task_id"]
        evidence["task_id"] = task_id[0]
    rank = re.search(r"第([一二三四五六七八九十]|\d+)(?![一二三四五六七八九十\d])个?(?:窗口)?", text)
    if rank:
        expected["window_rank"] = int(rank[1]) if rank[1].isdigit() else "一二三四五六七八九十".index(rank[1]) + 1
        evidence["window_rank"] = rank[0]
    hours = rules._detect_scan_hours(text)
    if hours:
        expected["scan_hours"] = hours
        evidence["scan_hours"] = rules.SCAN_HOURS_PATTERN.search(text)[0]
    return expected, evidence, ambiguous


def validate_model_candidate(query: str, candidate: ParsedTaskRequest, *, context: dict | None,
                             reference_time: datetime) -> ParsedTaskRequest:
    context = context or {}
    expected, evidence, ambiguous = _constraints(query, reference_time)
    if candidate.intent == "create_task":
        primary = recover_creation_location(query)
        if primary:
            expected["location"], evidence["location"] = primary["value"], primary["evidence"]
    recoveries = (candidate.semantic_validation or {}).get("field_recoveries", [])
    context_intent = context.get("pending_task_intent") or context.get("intent")
    inherited_intent = "intent" not in expected and context_intent and (
        expected or rules._is_retry_input(query) or re.search(r"不变|改成|改为|换成|换为", query)
    )
    if inherited_intent:
        expected["intent"] = context_intent
    pending_fields = set(context.get("semantic_pending_fields", [])) & {"intent", *FIELDS}
    route = get_business_route(candidate.intent)
    relevant = set(route.required_fields + route.optional_fields) if route else set(FIELDS)
    relevant &= set(FIELDS)
    checks = []
    for field in ("intent", *FIELDS):
        if field != "intent" and field not in relevant:
            continue
        value = candidate.intent if field == "intent" else candidate.parsed.get(field)
        source, reason = "rule", "explicit_input"
        if field == "intent" and inherited_intent:
            source, reason = "context", "inherited_intent"
        reference = expected.get(field)
        explicit_correction = field in expected and not (field == "intent" and inherited_intent)
        if field in {"location", "locations"}:
            values = value if isinstance(value, list) else [value]
            explicit_correction = explicit_correction or any(isinstance(v, str) and v and v in query for v in values)
        if field == "task_id" and re.search(r"这个任务|当前任务|该任务|此任务", query):
            explicit_correction = True
        if field in pending_fields and not explicit_correction:
            checks.append(dict(field=field, status="unverified", value=value, expected=None,
                               source="context", reason="awaiting_correction", evidence=""))
            continue
        if field in ambiguous:
            checks.append(dict(field=field, status="unverified", value=value, expected=None,
                               source="rule", reason="ambiguous_input", evidence=""))
            continue
        if reference is None and field != "intent" and field in context:
            can_inherit = context_intent in {candidate.intent, expected.get("intent")}
            new_creation = candidate.intent == "create_task" and context.get("pending_task_intent") != "create_task"
            if field == "task_type" and candidate.intent in {"evaluate", "recommend", "compare", "create_task"}:
                can_inherit = True
            elif new_creation:
                can_inherit = False
            mentioned = re.search(MENTION.get(field, r"(?!)"), query)
            if field in {"location", "locations"}:
                values = value if isinstance(value, list) else [value]
                if any(isinstance(item, str) and item and item in query for item in values):
                    mentioned = True
            if re.search(KEEP.get(field, r"(?!)"), query):
                mentioned = None
            if (new_creation and field in {"location", "date", "start_time", "end_time"}
                    and value is not None and not mentioned and _canonical(field, value) == _canonical(field, context[field])):
                checks.append(dict(field=field, status="conflict", value=value, expected=None,
                                   source="context", reason="new_task_context_not_allowed", evidence=""))
                continue
            if field == "task_id":
                can_inherit = bool(re.search(r"这个任务|该任务|此任务|选择第|就选第", query))
                reference = context.get("current_task_id") or context.get("task_id") if can_inherit else None
            elif can_inherit and not mentioned:
                reference = context[field]
            if reference is not None:
                source, reason = "context", "inherited_field"
                # A deferred create deliberately leaves inheritance to ContextMerge.
                if value is None and candidate.intent == "create_task":
                    value = reference
        if field == "task_id" and reference is None and re.search(r"这个任务|该任务|此任务|选择第|就选第", query):
            reference = context.get("current_task_id") or context.get("task_id")
            source, reason = "context", "current_task_reference"
        if reference is not None:
            status = "consistent" if _canonical(field, value) == _canonical(field, reference) else "conflict"
        else:
            status, source, reason = "unverified", "model", "rule_not_covered"
        if value is not None or reference is not None or field == "intent":
            if status == "consistent" and source == "rule" and any(
                    item["field"] == field and item["value"] == value for item in recoveries):
                reason = "explicit_input_recovered"
            checks.append(dict(field=field, status=status, value=value, expected=reference,
                               source=source, reason=reason, evidence=evidence.get(field, "")))
    conflicts = [c["field"] for c in checks if c["status"] == "conflict"]
    unclear = [c["field"] for c in checks if c["reason"] in {"ambiguous_input", "awaiting_correction"}]
    report = {"status": "conflict" if conflicts else "unverified" if any(c["status"] == "unverified" for c in checks) else "consistent",
              "requires_clarification": bool(conflicts or unclear), "checks": checks,
              "reference_time": reference_time.isoformat()}
    if recoveries:
        report["field_recoveries"] = recoveries
    candidate.semantic_validation = report
    observation = current_observation()
    if observation:
        observation.emit("state_update", metadata={"source": "semantic_validation", **report})
    if report["requires_clarification"]:
        fields = list(dict.fromkeys(conflicts + unclear))
        # Only independently checked values may become a clarification draft.
        safe = {c["field"]: c["value"] for c in checks if c["field"] != "intent" and c["status"] == "consistent"}
        safe["purpose"] = query
        message = "解析结果需要核对：" + "、".join(LABELS.get(f, f) for f in fields) + "。请重新明确这些条件。"
        raise SemanticConflictError(message, intent=candidate.intent if "intent" not in fields else None,
                                    target_endpoint=candidate.target_endpoint, parsed=safe, missing_fields=fields,
                                    parser_source=candidate.parser_source, semantic_validation=report)
    return candidate
