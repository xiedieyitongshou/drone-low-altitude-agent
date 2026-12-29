"""Identify explicit numeric questions and check evidence in the passage body only."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

Q = r"(?:多少|几|多大|多高)"
UNITS = {
    "speed": r"(?:公里每小时|千米每小时|每小时公里|公里/小时|千米/小时|km/h|kmh|米每秒|米/秒|m/s|码每小时)",
    "rain": r"(?:毫米|mm)(?:/h|/小时)?",
    "distance": r"(?:千米|公里|km|米)(?!每|/)",
    "duration": r"(?:分钟|小时|秒钟?|个?钟头|个小时|工作日|天|min\b|h\b|s\b)",
    "mass": r"(?:千克|公斤|kg|克)",
    "degree": r"(?:摄氏度|℃|°c|°|度)",
    "money": r"(?:元|块钱|人民币)",
    "ratio": r"(?:%|个百分点|成)",
}


def clean(s: str) -> str:
    return unicodedata.normalize("NFKC", s).lower().replace(" ", "")


def _quantity_kinds(text: str) -> list[str]:
    q = clean(text)
    # A decision about whether to re-evaluate is not itself a demand for a value.
    if re.search(
        r"(?:要|需要|是否|该|用不用|要不要)(?:再|重新)?(?:考虑|确认|检查|核对|调整|评估|盘算)(?:一下)?[吗么呢?]*$",
        q,
    ):
        return []
    # Referencing a set of already given hours is not asking for a duration.
    q = re.sub(r"(?:的|这|那|前面|已有)几个小时(?=都|是|已经|之间|里|内|中)", "上述时段", q)
    kinds = set()
    for kind, u in UNITS.items():
        if re.search(Q + u, q):
            kinds.add(kind)
    if re.search(
        r"百分之几|百分之多少|几个百分点|几成|占比多少|具体比例|(?:湿度|概率|几率|比例|占比|百分比).{0,10}(?:多少|多高|多大)",
        q,
    ):
        kinds.add("ratio")
    if re.search(r"多久|多长时间|时长.{0,4}多少|多少个小时", q):
        kinds.add("duration")
    if re.search(r"风速.{0,10}(?:多少|多高|多大)|时速多少|每小时多少公里", q):
        kinds.add("speed")
        if re.search(r"每小时多少公里", q):
            kinds.discard("distance")
    if re.search(r"降[雨水]量.{0,8}多少|雨量.{0,5}多少", q):
        kinds.add("rain")
    if re.search(r"多远|距离.{0,5}多少", q):
        kinds.add("distance")
    if re.search(r"默认(?:值)?(?:取|为|是|设为)几|最多(?:取|能配到|设为)几|最大能配到几", q) and not kinds:
        kinds.add("count")
    if re.search(r"多少钱|金额.{0,4}多少", q):
        kinds.add("money")
    return sorted(kinds)


# Neither a lone decimal point nor an arbitrary run of punctuation is a numeral.
DIGIT = r"[零〇一二两三四五六七八九]"
INTEGER = r"[零〇一二两三四五六七八九十百千万亿]+"
NUM = rf"(?:[0-9]+(?:\.[0-9]+)?|{INTEGER}(?:点{DIGIT}+)?|半)"
COUNT = re.compile(
    rf"(?:默认(?:值)?|上限|最大(?:值)?|最多|数量|(?:top-?)?k(?:值)?|取值)"
    rf"(?:分别)?(?:设为|设置为|配置为|取值为|为|是|取|可选|可取|支持|=|:)?"
    rf"(?P<num>{NUM})(?=$|个|项|条|处|组|种|次|[，,。;；、)~至到])"
)
# Metrics with the same units compete for ownership of each number.
# More specific expressions precede shorter names at the same position.
TERMS = {
    "ratio": {
        "rain_probability": r"降[雨水](?:的)?(?:概率|几率)|下雨(?:的)?(?:概率|几率|可能性)|下雨.{0,7}几率|降水可能性",
        "humidity": r"(?:相对)?湿度|空气潮湿|湿气",
        "battery": r"电池(?:的)?(?:剩余)?电量|返航(?:电量|余量)|剩余电|电量|留.{0,4}电",
        "transmission": r"透光率|透射率|透过率",
        "time_fraction": r"飞行时长|作业时长|任务窗口|时长缩短",
        "capacity": r"电池容量|容量衰减率",
    },
    "duration": {
        "retry": r"重试(?:间隔|时间|周期)?|再次尝试|重新请求",
        "cache": r"缓存(?:寿命|期限|时长)?|有效期|过期时间",
        "scan": r"扫描(?:时长|时间|范围)?|搜索范围|向后看|往后看|往后查",
        "window": r"最短连续(?:时长|窗口)|最短窗口|最小窗口|连续(?:稳定|飞行|时段|作业|窗口)|连续",
        "wait": r"待机(?:观察)?|静置|预热",
        "recovery": r"自动恢复|恢复排期|重新评估",
        "flight": r"飞行时长|续航时间|留空时长",
        "sampling": r"采样间隔|采集周期|更新频率",
    },
    "speed": {
        "return": r"返[程航](?:的)?(?:航速|速度|飞行速度)|返航限速",
        "wind": r"(?:阵风|平均风|气象风|最大风|风)速|时速风|风力|风刮",
        "flight": r"巡航速度|飞行速度|航速|空速|地速",
    },
    "rain": {"precipitation": r"降[雨水](?!概率)|雨量|雨下|下雨", "focal_length": r"焦距|焦长"},
    "degree": {"temperature": r"温度|加热|除雾|气温", "attitude": r"抖动|姿态|角度|偏航角"},
    "mass": {"takeoff": r"起飞重量|起飞质量", "payload": r"载重|载荷|负载"},
    "distance": {
        "visibility": r"能见度|可视距离",
        "radius": r"半径|离.{0,5}中心",
        "altitude": r"海拔|高度|飞高",
    },
    "money": {"fine": r"罚款|罚金", "price": r"费用|收费|价格"},
}
METRICS = {
    kind: re.compile("|".join(f"(?P<{tag}>{pat})" for tag, pat in items.items()))
    for kind, items in TERMS.items()
}
UNITS_EXT = dict(UNITS)
UNITS_EXT["speed"] = r"(?:公里/小时|千米/小时|公里每小时|千米每小时|km/h|kmh|米每秒|米/秒|m/s)"
UNITS_EXT["distance"] = r"(?:千米|公里|km|米)(?!每|/|h)"
UNIT_NUMBERS = {k: re.compile(NUM + u) for k, u in UNITS_EXT.items()}
UNIT_NUMBERS["ratio"] = re.compile(NUM + UNITS["ratio"] + "|百分之" + NUM)
UNIT_NUMBERS["speed"] = re.compile(NUM + UNITS_EXT["speed"] + "|每小时" + NUM + "(?:公里|千米)")
UNIT_NUMBERS["count"] = COUNT
ANCHORS = {
    "ratio": r"百分之(?:几|多少)|几成|几个百分点|多少%|多少|多高",
    "duration": r"(?:几|多少)(?:个)?(?:小时|分钟|钟头|秒|天)|多久|多长时间|多少",
    "speed": r"每小时多少|多少|多大|多快|多高|数值",
    "rain": r"多少|几毫米",
    "count": r"多少|几",
}
ASK = {k: re.compile(v) for k, v in ANCHORS.items()}
GENERAL = re.compile(r"多少|几|多高|多远|多大|多久")
QUALIFIERS = {
    "default": r"默认(?:值)?|缺省",
    "maximum": r"最大(?:值)?|上限|最多|最高可",
    "minimum": r"下限|最小值|最低可",
}


@dataclass(frozen=True)
class Need:
    kind: str
    metric: str | None
    qual: str | None = None

    def label(self) -> str:
        return "/".join(s for s in (self.kind, self.metric, self.qual) if s)


def names(kind, text):
    if kind not in METRICS:
        return []
    return list(METRICS[kind].finditer(text))


def local_metric(matches, start, end):
    """Bind within a clause. Prefer a preceding noun to a following noun on ties."""
    if not matches:
        return None

    def proximity(m):
        return (max(0, start - m.end(), m.start() - end), m.start() > end)

    return min(matches, key=proximity).lastgroup


def clauses(text: str) -> list[str]:
    return [p for p in re.split(r"[,，;；。!?！？\n]|(?<=后)(?=再|需要|应|请|返航|自动)", text) if p]


def requirements(original: str) -> list[Need]:
    q = clean(original)
    kinds = set(_quantity_kinds(original))
    if re.search(r"(?:多快|多大)(?:的)?风速|风速(?:的)?(?:具体)?数值|航速.{0,8}多少", q):
        kinds.add("speed")
    if re.search(r"(?:重试间隔|缓存时长|缓存有效期|待机时间|透光率|电量|风速).{0,6}是多少", q):
        if re.search("重试间隔|缓存时长|缓存有效期|待机时间", q):
            kinds.add("duration")
        if re.search("透光率|电量", q):
            kinds.add("ratio")
    if re.search(r"每小时多少(?:公里|千米)", q):
        kinds.discard("distance")
    # Prefer the locally asked quantity over conditions in earlier clauses.
    needs = []
    parts = clauses(q)
    for kind in sorted(kinds):
        last = None
        found = []
        for part in parts:
            matches = names(kind, part)
            anchors = list(ASK.get(kind, GENERAL).finditer(part))
            if anchors:
                for a in anchors:
                    metric = local_metric(matches, a.start(), a.end()) or last
                    qualifier = None
                    if kind in ("count", "duration"):
                        before = part[: a.start()]
                        attrs = [(m.end(), k) for k, p in QUALIFIERS.items() for m in re.finditer(p, before)]
                        if attrs:
                            qualifier = max(attrs)[1]
                    found.append(Need(kind, metric, qualifier))
            if matches:
                last = matches[-1].lastgroup
        if not found:
            found = [Need(kind, last)]
        if any(n.metric for n in found):
            found = [n for n in found if n.metric]
        needs.extend(found)
    return list(dict.fromkeys(needs))


def facts(text: str, kind: str):
    """Value, metric and qualifier belong together. Do not carry across sentences."""
    for sentence in re.split(r"[。;；!?\n]", text):
        recent = None
        for part in clauses(sentence):
            matches = names(kind, part)
            vals = list(UNIT_NUMBERS[kind].finditer(part))
            for i, v in enumerate(vals):
                start = v.start("num") if kind == "count" else v.start()
                left = vals[i - 1].end() if i else 0
                right = vals[i + 1].start() if i + 1 < len(vals) else len(part)
                prev = [m for m in matches if left <= m.start() and m.end() <= start]
                after = [m for m in matches if v.end() <= m.start() < right]
                metric = prev[-1].lastgroup if prev else None
                if not metric and after and (not i or part[v.end() : after[0].start()] == "的"):
                    metric = after[0].lastgroup
                if not metric and not matches:
                    metric = recent
                qualifiers = {tag for tag, pat in QUALIFIERS.items() if re.search(pat, part[left:start])}
                yield metric, qualifiers, v.group()
            if matches:
                recent = matches[-1].lastgroup


def passage_body(content: str) -> str:
    body = content.split("片段:", 1)[-1]
    return re.split(r"\n(?:知识类型|任务类型|关键词|风险标签|适用地区)[:：]", body, maxsplit=1)[0]


def missing(content: str, needs: list[Need]) -> str | None:
    body = clean(passage_body(content))
    for need in needs:
        if not any(
            (need.metric is None or term == need.metric) and (need.qual is None or need.qual in attrs)
            for term, attrs, _ in facts(body, need.kind)
        ):
            return need.label()
    return None
