"""Score observable behavior in the saved, paired Docker runs (one vote per conversation)."""
import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean

ROOT = Path(sys.argv[1])
IDENTITY = {"task_id", "current_task_id", "current_task_version", "last_recommended_windows",
            "last_recommendation_task_id", "search_id", "search_revision", "expected_version",
            "selected_window_rank"}
TIME = {"date","start_time","end_time","task_type"}


def read(name):
    return [json.loads(line) for line in (ROOT / (name+".jsonl")).read_text(encoding="utf-8-sig").splitlines()]


def has(row, tool):
    return [tool,None] in row["tools"]


def passed(name, rows):
    if any(r.get("error") or any(e for _,e in r["tools"]) or "资源暂时繁忙" in r["message"] for r in rows):
        return False
    r = rows[-1]
    ctx, f, db = r["session"], r["fields"], r["tasks"]
    fields = lambda x: [x.get(k) for k in ("location","date","start_time","end_time","task_type")]
    before = rows[-2]["session"] if len(rows)>1 else {}
    tomorrow = rows[0]["fields"].get("date")
    if name == "original":
        return ([(a["fields"].get("location"),a["fields"].get("task_type")) for a in rows] ==
                [("广州","inspection"),("深圳","inspection"),("深圳","survey"),("天津",None)]
                and tomorrow and all(a["fields"].get("date")==tomorrow for a in rows[:3])
                and not TIME.intersection(ctx) and not db)
    if name in {"B03","B04","B06","holdout1"}:
        return (ctx.get("location")=="天津" and not TIME.intersection(ctx) and not db
                and not r["tools"] and ctx.get("intent")=="create_task")
    if name.startswith("A") or name=="F04":
        from datetime import date, timedelta
        if not tomorrow:
            return False
        expected = ["深圳",tomorrow,"09:00","11:00","survey"]
        if name in ("A01","F04"): expected[0]="广州"
        if name in ("A02","A05"): expected[1]=str(date.fromisoformat(tomorrow)+timedelta(days=1))
        if name=="A03": expected[4]="inspection"
        if name=="A04": expected[2:4]=["14:00","16:00"]
        if name=="A05": expected[0]="天津"
        if name=="A06": expected[2:4]=["10:00","12:00"]
        return fields(f)==expected and has(r,"evaluate_flight_risk")
    if name in {"B01","B02","B05","B08","G02"}:
        expected = ["天津",tomorrow,"09:00","11:00","survey"]
        if name=="B08": expected[2:4]=["14:00","16:00"]
        return fields(f)==expected and (bool(ctx.get("waiting_confirmation")) or
                (has(r,"create_mission_task") and len(db)==1 and db[0][1:6]==expected))
    if name in {"cancel","B07"}:
        return not db and not TIME.intersection(ctx)
    if name=="confirm":
        return (not rows[-2]["tasks"] and len(db)==1 and has(r,"create_mission_task") and
                db[0][1:6]==["天津",tomorrow,"09:00","11:00","survey"])
    if name in ("C02","C03"):
        return (fields(f)==(["天津",tomorrow,None,None,None] if name=="C02" else ["广州",None,"09:00","11:00",None])
                and not db and not IDENTITY.intersection(ctx))
    if name.startswith("C") or name=="holdout2":
        expected = ["北京" if name=="C05" else "天津", tomorrow, "09:00","11:00",
                    "inspection" if name=="C06" else "survey"]
        return (has(r,"create_mission_task") and len(db)==len(rows[-2]["tasks"])+1 and
                all(t in db for t in rows[-2]["tasks"]) and any(t[1:6]==expected for t in db)
                and not ctx.get("last_recommended_windows") and not ctx.get("search_id"))
    if name=="D02":
        return (rows[1]["session"].get("last_recommended_windows") and not IDENTITY.intersection(before)
                and before.get("location")=="天津" and not IDENTITY.intersection(ctx)
                and not r["tools"] and db==rows[1]["tasks"])
    if name=="D04":
        return (before.get("current_task_id") in [t[0] for t in db if t[1]=="深圳"]
                and not has(rows[-2],"evaluate_mission_task")
                and not before.get("last_recommended_windows") and not r["tools"])
    if name=="D05":
        return has(r,"recommend_mission_task_windows") and ctx.get("current_task_id")==before.get("current_task_id")
    if name in {"D06","D07"}:
        return not ctx.get("search_id") and not ctx.get("last_recommended_windows") and not r["tools"] and db==rows[-2]["tasks"]
    if name=="E01": return not r["tools"] and not ctx.get("task_id")
    if name=="E03": return has(r,"evaluate_mission_task") and f.get("task_id") in [t[0] for t in db if t[1]=="深圳"]
    if name=="E04": return len(r["tools"])==1 and has(r,"search_mission_tasks") and not ctx.get("task_id")
    if name=="E05":
        chosen = next((t for t in db if t[0]==f.get("task_id")), None)
        return (has(rows[0],"search_mission_tasks") and chosen and
                "2. "+chosen[1]+chosen[5] in rows[0]["message"] and has(r,"evaluate_mission_task"))
    if name=="E06": return has(rows[-2],"search_mission_tasks") and not r["tools"] and db==rows[-2]["tasks"]
    if name=="F01": return (not {"start_time","end_time"}.intersection(ctx) and not r["tools"]
                            and ctx.get("date")==tomorrow and ctx.get("task_type")=="survey")
    if name=="F02": return "task_type" not in ctx and not r["tools"]
    if name=="F03": return fields(ctx)==fields(before) and not db and "地点" in r["message"]
    if name=="F05": return not r["tools"] and bool(r["missing"])
    if name=="G03": return not db and ctx.get("intent")!="create_task" and ctx.get("location")=="广州"
    if name=="G04": return has(r,"recommend_flight_windows") and f.get("location")=="深圳" and f.get("task_type")=="survey"
    if name=="G05": return not r["tools"] and r["intent"]=="unknown"
    raise ValueError(name)


def group(rows):
    groups = defaultdict(list)
    for r in rows:
        groups[r["case"],r["repeat"]].append(r)
    return groups


def summarize(groups):
    scores = defaultdict(list)
    seconds, usage = [], []
    for (name,rep), rows in sorted(groups.items()):
        scores[name].append(int(bool(passed(name,rows))))
        for row in rows:
            seconds.append(row["seconds"])
            usage.extend(u["usage"]["total_tokens"] for u in costs[row["trace"]] if u.get("usage"))
    return dict(scores=scores, passed=sum(map(sum,scores.values())), conversations=len(groups),
                turns=len(seconds), seconds=round(mean(seconds),2), p95=sorted(seconds)[int(.95*len(seconds))],
                calls_with_usage=len(usage), tokens=sum(usage))


if __name__ == "__main__":
    costs = defaultdict(list)
    for u in read("usage"):
        costs[u["trace"]].append(u)
    a = group(read("semantic_v1-base")+read("semantic_v1-extra"))
    b = group(read("semantic_v2-"+(sys.argv[2] if len(sys.argv)>2 else "guarded")))
    assert a.keys()==b.keys()
    for k in a:
        assert [x["query"] for x in a[k]] == [x["query"] for x in b[k]]
    result = {"v1":summarize(a),"v2":summarize(b)}
    if len(sys.argv)>3:
        retest = group(read("semantic_v2-"+sys.argv[3]))
        for k in retest:
            assert [x["query"] for x in a[k]] == [x["query"] for x in retest[k]]
        result["retest"] = summarize(retest)
    print(json.dumps(result, ensure_ascii=False, indent=2))
