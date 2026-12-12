"""Explicit language evidence for recommendation permissions and continuations."""
import re

DURATION_PATTERN = r"(?:至少(?:连续)?|连续|最短)\s*(\d+|[一二两三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九])\s*(?:个)?小时"


def search_options(query: str, *, followup=False):
    from app.services.nl_parser import _detect_locations
    values = {}
    if re.search(r"不能换地点|不能更换地点|不换地点|不允许换|不要换地点|地点不能[变换]|只在|只能在|不可以", query):
        values["allow_location_change"] = False
    elif re.search(r"允许换|可以换|可以去|不行.{0,8}(?:去|试)|没.{0,3}窗口.{0,8}(?:去|试)", query) or (followup and re.match(r"^(可以|允许|同意|好的|行)[，,。\s]*", query)):
        values["allow_location_change"] = True
    marker = re.search(r"候选(?:地点)?(?:是|为|有|[:：])?|备选(?:地点)?(?:是|为|有|[:：])?|(?:不行|没窗口|无窗口).{0,8}?(?:去|试试|试)|可以去|试试", query)
    tail = query[marker.end():] if marker else query if followup else ""
    if tail:
        tail = re.split(r"[，,。；;]\s*(?:只要|只接受|仅适飞|不要慎飞|时间|至少|连续|地点不能)", tail)[0]
        tail = re.sub(r"^(?:可以|允许|同意|好的|行)(?:(?:更换|换)(?:个)?(?:地点|地方))?[，,。\s]*", "", tail)
        locations = _detect_locations(tail)
        if locations:
            values["candidate_locations"] = list(dict.fromkeys(locations))
    if re.search(r"只要适飞|仅适飞|不要慎飞|只接受适飞", query):
        values["risk_policy"] = "suitable_only"
    duration = re.search(DURATION_PATTERN, query)
    if duration:
        number = duration[1]
        digits = {letter: index for index, letter in enumerate("零一二三四五六七八九")}
        digits["两"] = 2
        if number.isdigit():
            hours = int(number)
        elif "十" in number:
            left, right = number.split("十", 1)
            hours = (digits.get(left, 1) if left else 1) * 10 + digits.get(right, 0)
        else:
            hours = digits[number]
        values["min_window_hours"] = hours
    return values


def without_candidates(query):
    marker = re.search(r"[，,。；;]?\s*(?:候选(?:地点)?|备选(?:地点)?|(?:不行|没窗口|无窗口).{0,8}?(?:去|试试|试)|可以去)", query)
    return query[:marker.start()] if marker else query


def parse_search_followup(query, context):
    from app.services.nl_parser import ParsedTaskRequest, _detect_date, _detect_time_range
    if not context or not context.get("search_id"):
        return None
    if re.search(r"重新|新建|创建|评估|复核|选第|选择|改成|改为|改时间|换成|取消任务", query) or _detect_date(query) or all(_detect_time_range(query)):
        return None
    options = search_options(query, followup=True)
    if "risk_policy" in options or "min_window_hours" in options:
        return None
    if not options and not re.fullmatch(r"继续[。！!\s]*", query):
        return None
    source_intent = context.get("pending_task_intent") or context.get("intent")
    task_id = (context.get("task_id") or context.get("current_task_id")) if source_intent in {"recommend_task", "compare_task"} else None
    parsed = {**context, **options}
    if task_id:
        parsed["task_id"] = task_id
    else:
        parsed.pop("task_id", None)
    intent = "compare_task" if source_intent == "compare_task" else "recommend_task" if task_id else "recommend"
    endpoint = "/tasks/{task_id}/compare" if intent == "compare_task" else "/tasks/{task_id}/recommend" if intent == "recommend_task" else "/cruise/recommend"
    return ParsedTaskRequest(intent=intent, target_endpoint=endpoint,
        parsed=parsed, warnings=[], context_used=True)
