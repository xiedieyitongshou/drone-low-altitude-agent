"""Freeze labels before scoring. No knowledge documents or queries added to the serving index."""
from pathlib import Path
import json

here = Path(__file__).resolve().parent
root = here.parents[2]
replay = json.loads((root / "docs/evidence/rag-applicability-20261120/真实知识库Agent回放.json").read_text(encoding="utf-8-sig"))
cases = []
for item in replay["results"]:
    cases.append(dict(id=item["case_id"], group="replay" if item["expected_id"] else "negative_replay",
                      expected=item["expected_id"], payload=item["tool_calls"][0]["input"]))

pairs = [
    ("advice-thunderstorm-delay-001", "cruise", None, "雷暴强对流时需要延后执行吗？", "打雷闪电的时候，出发时间是不是该往后挪？"),
    ("advice-thunderstorm-cancel-002", "survey", None, "雷暴时测绘任务要取消当前窗口吗？", "要做高精度航测，碰上电闪雷鸣，这一趟还该硬着头皮做吗？"),
    ("advice-high-wind-reduce-risk-001", "cruise", None, "高风速下如何缩短任务窗口并确认返航余量？", "风有点猛，还没到停飞的程度，出去多久、留多少电回来要重新考虑吗？"),
    ("advice-high-wind-change-task-002", "survey", None, "大风时测绘能否切换任务类型？", "风吹得厉害又非得现在干活，能把精细航测换成对平稳程度要求低的活吗？"),
    ("advice-rainfall-delay-001", "cruise", None, "持续降水是否需要改期？", "外面一直在下雨，原来定的那一趟要不要推迟？"),
    ("advice-humidity-equipment-002", "hover", None, "高湿环境下镜头结露和电池状态怎么检查？", "空气很潮，起飞前相机起雾和供电方面要留神什么？"),
    ("advice-warning-yellow-caution-001", "cruise", None, "黄色高风险预警下作业建议", "气象部门亮了黄灯，可中间还有一小段能飞，原计划要调整吗？"),
    ("advice-warning-orange-cancel-002", "cruise", None, "橙色高风险预警下是否取消任务？", "气象警报已经升到橙色，这一趟还继续吗？"),
    ("advice-hover-sensitive-001", "hover", None, "悬停拍摄遇大风如何选择稳定窗口？", "想让飞机定在空中拍照，风一阵一阵的，是不是等平稳些再拍？"),
    ("advice-survey-precision-002", "survey", None, "测绘任务为什么要保证连续稳定时段？", "要做航测，适合起飞的几个小时都隔开了，能分开做还是等一段完整的好天气？"),
    ("policy-national-regulation-check-001", "cruise", None, "无人驾驶航空器飞行管理暂行条例适用提示", "全国通用的要求里，出发前除了看这片天能不能飞，还该确认哪些合规事项？"),
    ("policy-registration-activation-001", "cruise", None, "无人机实名登记与设备激活注意事项", "这架飞机换了运营公司，以前填的身份资料还要再核对吗？"),
    ("policy-shenzhen-airspace-check-001", "cruise", "深圳", "深圳机场净空保护区与临时管控怎么核查？", "在深圳机场附近放飞机，拿不准这块地方让不让飞，该找谁确认？"),
    ("policy-guangzhou-controlled-airspace-001", "cruise", "广州", "广州大型活动区域和临时安保有哪些限制？", "广州有场大型演唱会，场馆周边的航拍要看谁发布的消息？"),
    ("policy-geozone-check-001", "cruise", None, "DJI FlySafe 地理围栏解禁提示", "大疆的飞机在地图上弹出一块锁住的区域，起飞前该怎么对待这个提示？"),
]
for i, (expected, task, city, literal, indirect) in enumerate(pairs,1):
    for group, query in (("direct", literal), ("paraphrase", indirect)):
        p = dict(task_type=task, top_k=3, query=query)
        if city:
            p["city"]=city
        cases.append(dict(id=group[0].upper()+str(i).zfill(2), group=group, expected=expected, payload=p))

for i,(query, city) in enumerate([
    ("深圳无人机报备的具体收费金额是多少？", "深圳"),
    ("广州无人机禁飞区的精确经纬度边界是什么？", "广州"),
    ("如何更换无人机电机轴承？", None),
    ("测绘无人机的相机焦距应该设成多少毫米？", None),
    ("DJI FlySafe 解禁客服的电话号码是多少？", None),
    ("无人机第三者责任保险哪家公司保费最便宜？", None),
], 3):
    p = dict(task_type="survey" if "测绘" in query else "cruise", top_k=3, query=query)
    if city:
        p["city"]=city
    cases.append(dict(id=f"NA{i}", group="negative_extra", expected=None, payload=p))

for i,(expected, ctx) in enumerate([
    ("advice-thunderstorm-delay-001", dict(task_type="cruise", scene="evaluate", overall_decision="慎飞", risk_tags=["thunderstorm"], risk_reasons=["有雷暴风险"])),
    ("advice-humidity-equipment-002", dict(task_type="hover", scene="evaluate", overall_decision="慎飞", risk_tags=["high_humidity"], risk_reasons=["相对湿度较高"])),
    ("advice-rainfall-delay-001", dict(task_type="cruise", scene="history", overall_decision="慎飞", risk_tags=["rainfall"], risk_reasons=["持续降水"])),
    ("advice-warning-orange-cancel-002", dict(task_type="cruise", scene="evaluate", overall_decision="禁飞", warning_pairs=[["暴雨","orange"]])),
    ("advice-recommend-window-001", dict(task_type="cruise", scene="recommend", overall_decision="适飞")),
    ("advice-compare-topk-002", dict(task_type="cruise", scene="compare", overall_decision="适飞")),
], 1):
    cases.append(dict(id=f"B{i}", group="business", expected=expected, payload=dict(top_k=3, **ctx)))
assert len(cases)==len({c['id'] for c in cases})==50
(here / "cases.json").write_text(json.dumps(cases,ensure_ascii=False,indent=2), encoding="utf-8")
