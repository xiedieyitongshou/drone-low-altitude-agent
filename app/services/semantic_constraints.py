"""Literal parameter normalization and bounded pre-execution checks.

This module does not choose a main intent or extract a city. It converts explicit
date/quantity expressions, validates selectors against trusted records, and
rejects explicit request shapes the single-operation contract cannot execute.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import re

NUM = r"(?:-?\d{1,12}(?:\.\d{1,6})?|[零〇一二两三四五六七八九十百千万]{1,12}|半)"
QUANTITY = rf"(?P<number>{NUM})\s*(?:个)?(?P<half>半)?\s*(?P<unit>小时|分钟|天|时|分)(?:\s*(?P<minutes>{NUM})\s*分(?:钟)?)?"
SCAN = re.compile(rf"(?:未来|接下来|往后|今后)\s*(?:的)?\s*{QUANTITY}")
DURATION = re.compile(rf"(?:(?:至少|最少|最短|需要|要)\s*(?:连续)?|连续(?:时长)?\s*(?:改成|改为|定为|为|是)?)\s*{QUANTITY}")
BARE_QUANTITY = re.compile(QUANTITY)
ORDINAL = re.compile(rf"第\s*(?P<n>{NUM})\s*(?:个|号)?")
DATE = re.compile(r"\d{4}(?:-\d{1,2}-\d{1,2}|/\d{1,2}/\d{1,2}|年\d{1,2}月\d{1,2}[日号])|大后天|后天|明天|今天|明早|明晚|今晚|今早|(?:下下|下|本|这)?(?:周|星期|礼拜)[一二三四五六日天]")
CLOCK = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)")
EXPLICIT_CLOCK = re.compile(rf"{NUM}\s*(?:[:：点时])")
PERIODS = {'上午': ('06:00','12:00'), '下午': ('13:00','18:00')}


@dataclass(frozen=True)
class Quantity:
    field: str
    hours: Decimal
    span: str


def number(text: str) -> Decimal:
    if text == '半': return Decimal('0.5')
    try: return Decimal(text)
    except InvalidOperation: pass
    digits = {c:n for n,c in enumerate('零一二三四五六七八九')}
    digits.update({'两':2, '〇':0})
    total, section, current = 0, 0, 0
    for char in text:
        if char in digits: current = digits[char]
        elif char in {'十','百','千'}:
            section += (current or 1) * {'十':10,'百':100,'千':1000}[char]; current = 0
        elif char == '万':
            total += (section + current or 1)*10000; section = current = 0
        else: raise ValueError('Unsupported numeric notation')
    return Decimal(total+section+current)


def _hours(match):
    amount = number(match['number']) + (Decimal('0.5') if match['half'] else 0)
    amount *= {'天':Decimal(24),'小时':Decimal(1),'时':Decimal(1),'分钟':Decimal(1)/60,'分':Decimal(1)/60}[match['unit']]
    if match['minutes']:
        amount += number(match['minutes']) / 60
    return amount


def quantities(text):
    result = []
    for field, pattern in [('scan_hours',SCAN),('min_window_hours',DURATION)]:
        seen = set()
        for m in pattern.finditer(text):
            # Nested "连续" inside "至少连续" denotes the same constraint.
            amount = _hours(m)
            key=(field,amount)
            if key not in seen:
                seen.add(key); result.append(Quantity(field,amount,m[0]))
    return result


def selected_quantity(quote, field):
    matches = [q for q in quantities(quote) if q.field == field]
    if len(matches) == 1: return matches[0].hours
    # A model-selected bare span such as "三个小时" is still verifiable in
    # its explicitly designated duration slot; never infer from time bounds.
    m = BARE_QUANTITY.fullmatch(quote.strip())
    return _hours(m) if m and field == 'min_window_hours' else None


def normalize_date(span, today):
    current = date.fromisoformat(today)
    offsets = {'今天':0,'今早':0,'今晚':0,'明天':1,'明早':1,'明晚':1,'后天':2,'大后天':3}
    if span in offsets: return (current+timedelta(days=offsets[span])).isoformat()
    match = re.fullmatch(r'(下下|下|本|这)?(?:周|星期|礼拜)([一二三四五六日天])', span)
    if match:
        target = '一二三四五六日'.find(match[2].replace('天','日'))
        if match[1]:
            monday=current-timedelta(days=current.weekday())
            return (monday+timedelta(days={'下下':14,'下':7,'本':0,'这':0}[match[1]]+target)).isoformat()
        return (current+timedelta(days=(target-current.weekday())%7)).isoformat()
    parts = re.fullmatch(r'(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})[日号]?', span)
    return date(*map(int,parts.groups())).isoformat() if parts else None


def date_values(query, today):
    return [(m[0], normalize_date(m[0],today)) for m in DATE.finditer(query)]


def date_evidence(value, quote, query, today):
    # Date qualifiers (e.g. 截至) are not part of the calendar token.
    candidates = date_values(quote,today) if isinstance(quote,str) and quote and quote in query else []
    if not candidates: candidates = date_values(query,today)
    exact = [span for span, normalized in candidates if normalized == value]
    return exact[0] if exact else None


def has_date_update(query):
    return bool(DATE.search(query))


def period_window(query):
    if EXPLICIT_CLOCK.search(query): return None
    found = {value for key,value in PERIODS.items() if key in query}
    return next(iter(found)) if len(found)==1 else None


def ordinals(query):
    return list(dict.fromkeys(number(m['n']) for m in ORDINAL.finditer(query))) if '窗口' in query or '第' in query else []


def issue(field, code, message, evidence=''):
    return {'field':field,'code':code,'message':message,'evidence':evidence}


def task_feasibility_evidence(query):
    """A positive task-feasibility question cannot execute window recommendation.

    This bounded business check only applies after the model has identified an
    existing-task operation. Quoted, negated and window-subject phrases do not
    establish this goal. It is not a general intent classifier.
    """
    quoted=[m.span() for m in re.finditer(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"',query)]
    pattern=r'(?:能不能|能否|可不可以|可否|是否(?:能够|可以|能)?)(?:安全|正常|直接)?(?:执行|起飞|飞行|飞)'
    for match in re.finditer(pattern,query):
        if any(start<=match.start()<end for start,end in quoted):continue
        prefix=query[max(0,match.start()-18):match.start()]
        if re.search(r'(?:不想|不用|不要|无需|不必|不需要|别)[^，,；;。]{0,14}$',prefix):continue
        if re.search(r'(?:窗口|时段)[^，,；;。]{0,8}$',prefix):continue
        return match[0]
    return None


OPERATIONS = [
 ('create', re.compile(r'(?:创建|新建|建立|登记|新增|建).{0,48}?(?:任务单|任务)')),
 ('compare', re.compile(r'比较|比选|对比')),
 ('evaluate', re.compile(r'适飞评估|风险评估|重新评估|评估|重评|重新算(?:一下)?')),
 ('recommend', re.compile(r'(?:推荐|寻找|查找|找|列出).{0,24}?(?:窗口|时段)')),
 ('select', re.compile(r'选择|选定|选(?=最|第|一个|[一二两三四五六七八九十]个)')),
]
CONNECTOR = re.compile(r'[，,；;]|然后|接着|随后|并且|同时|再|并')
NEGATED = re.compile(r'(?:不是|不要|不用|无需|别|不需要)[^，,；;]{0,10}$')


def request_scope_issues(query, raw):
    if raw.get('intent') == 'knowledge' or raw.get('action') in {'irrelevant','unsupported'}: return []
    problems = []
    physical = re.search(r'(?:连接|接管|控制).{0,8}(?:无人机|飞控)|解锁.{0,6}(?:电机|马达)|(?:立即|马上|现在|立刻)\s*(?:起飞|降落)(?!前|之前|检查)',query)
    unsupported = re.search(r'(?:取消|撤销).{0,16}(?:任务|任务单)|(?:删除|清空).{0,16}(?:历史记录|全部记录)',query)
    if physical or unsupported:
        match=physical or unsupported
        return [issue('intent','unsupported_operation','当前工具不支持该操作，请改述需要完成的业务。',match[0])]
    count = re.search(rf'(?P<n>{NUM})\s*(?:个|项|张)?\s*(?:无人机)?任务(?:单)?',query)
    if count and number(count['n']) > 1:
        problems.append(issue('intent','multiple_tasks','当前请求接口一次处理一项任务，请拆分任务。',count[0]))
    matches=[]
    for kind,pattern in OPERATIONS:
        for m in pattern.finditer(query):
            if not NEGATED.search(query[max(0,m.start()-12):m.start()]): matches.append((m.start(),m.end(),kind))
    # Descriptive verbs inside a task name do not denote a second operation.
    matches=[m for m in matches if not any(a<=m[0] and b>=m[1] and (a,b)!=(m[0],m[1]) for a,b,k in matches)]
    matches.sort()
    if any(a[1]<=b[0] and CONNECTOR.search(query[a[1]:b[0]]) for a,b in zip(matches,matches[1:])):
        problems.append(issue('intent','multiple_operations','该请求包含有先后依赖的多项操作，请明确先执行哪一项。',query))
    return problems
