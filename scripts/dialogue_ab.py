"""Run inside a disposable Docker network with a dedicated PostgreSQL server."""
import json
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

STRATEGY = os.environ["NL_PARSER_STRATEGY"]
if os.environ["DATABASE_URL"] != "postgresql+psycopg://postgres@drone-sem-pg28/postgres":
    raise RuntimeError("Isolated test database required")
from app.db.base import Base
from app.db.session import engine, SessionLocal
from app.db.models import User, MissionTask, AgentTraceEventRecord as Event
from app.services.task_orchestrator import orchestrate_task_query, session_memory_store
from app.services import semantic_task_parser as parser
from app.utils.timezone import now_in_app_timezone

S1 = "明天广州上午9点到11点巡检能飞吗？|深圳呢？|那换成测绘呢？"
S2 = "帮我创建明天上午9点到11点的测绘任务，地点还没定。"
S3 = "帮我创建一个明天广州上午9点到11点的巡检任务。|给这个任务推荐合适的飞行窗口。"
RESET = "算了，重新创建一个天津的任务。"
CASES = {
    "original": "帮我查一下明天广州的巡检任务。|深圳呢？|那换成测绘呢？|" + RESET,
    "B03": S2 + "|" + RESET,
    "D02": S3 + "|" + RESET + "|就选第一个窗口。",
    "C01": S1 + "|再创建一个天津的任务，其他不变。",
}
for group, prefix, turns in [
    ("A", "明天深圳上午9点到11点测绘能飞吗？", "广州呢？|后天呢？|换成巡检|下午两点到四点呢？|后天去天津呢？|那还是明天上午十点到十二点吧"),
    ("B", S2, "天津|地点就选天津吧||之前那个不要了，建个天津的|不用重新创建，就把地点填天津|从头来，这次去天津|算了，不建了|天津，时间改成下午两点到四点"),
    ("C", "明天深圳上午9点到11点测绘能飞吗？", "|新建天津任务，只保留日期|新建广州任务，时间段沿用之前的，日期另定|新建一个天津的测绘任务，日期和时间都一样|同样的计划再建一个，地点改成北京"),
    ("F", "明天深圳上午9点到11点测绘能飞吗？", "时间先不确定|任务类型还没想好||不要深圳了，改成广州|日期保持不变，但具体哪天我还没定"),
]:
    for i, turn in enumerate(turns.split("|"), 1):
        if turn:
            CASES[f"{group}{i:02}"] = prefix + "|" + turn
CASES.update(C06=S3+"|把这个任务复制一份到天津", D05=S3+"|给这个任务重新推荐窗口",
             D06=S3+"|重新创建一个任务，然后继续", D07=S3+"|取消这次推荐，重新开始",
             F03=S2+"|不要重新创建，继续刚才那个",
             G02=S2+"|顺便问下无人机飞行需要报备吗？|地点填天津",
             G03=S2+"|先不创建了，查一下广州明天天气", G04=S1+"|重新推荐一下适合的执行时间", G05="继续",
             D04=S3+"|切换到深圳测绘任务|选第二个窗口",
             E01="帮我看看之前那个任务", E05="评估广州的任务|第二个", E03="评估深圳的测绘任务",
             E04="帮我评估天津的任务", E06=S3+"|评估广州的任务|第一个",
             confirm=S2+"|天津|确认创建", cancel=S2+"|天津|放弃创建",
             holdout1=S2+"|刚才那份先作废吧，这次安排到天津。",
             holdout2=S1+"|照刚才深圳的安排，天津也来一份。")


def run(pair):
    name, repeat = pair
    uid = uuid.uuid4().hex
    with SessionLocal() as db:
        db.add(User(id=uid, username=uid, password_hash="disabled"))
        db.flush()
        if name.startswith("E") or name == "D04":
            from datetime import timedelta
            for city, kind in [("深圳","survey"), ("广州","survey"), ("广州","inspection")]:
                db.add(MissionTask(user_id=uid, title=city+kind, location_text=city, task_type=kind,
                                   task_date=str(now_in_app_timezone().date()+timedelta(days=1)),
                                   start_time="09:00", end_time="11:00"))
        db.commit()
    for step, query in enumerate(CASES[name].split("|"), 1):
        start = time.monotonic()
        row = dict(case=name, repeat=repeat, step=step, query=query, strategy=STRATEGY)
        try:
            with SessionLocal() as db:
                response = orchestrate_task_query(query, session_id=uid, user_id=uid, db=db)
            meta = response.semantic_validation or {}
            ctx = session_memory_store.get(uid, user_id=uid) or {}
            with SessionLocal() as db:
                events = db.query(Event).filter_by(trace_id=response.trace_id).order_by(Event.id).all()
                rows = db.query(MissionTask).filter_by(user_id=uid).all()
                row.update(trace=response.trace_id, source=response.parser_source, intent=response.intent,
                           action=meta.get("action"), raw=meta.get("raw_action"), missing=meta.get("missing_fields"),
                           sources=meta.get("field_sources"), message=response.message[:180],
                           fields={k:v for k,v in response.parsed.items() if not isinstance(v,dict)},
                           tools=[[e.tool_name,e.error_code] for e in events if e.event_type=="tool_result"],
                           model=[{k:v for k,v in {**(e.metadata_json or {}), **(e.output_summary_json if isinstance(e.output_summary_json, dict) else {})}.items() if k in
                                   ("model","http_status","provider","usage_metadata","usage","input_tokens","output_tokens","total_tokens")}
                                  for e in events if (e.metadata_json or {}).get("model")],
                           session={k:len(v) if isinstance(v,list) else v for k,v in ctx.items()
                                    if not isinstance(v,dict) and k!="user_id"},
                           tasks=[[t.id,t.location_text,t.task_date,t.start_time,t.end_time,t.task_type,t.version,
                                   bool(t.selected_window_json)] for t in rows])
        except Exception as exc:
            row["error"] = type(exc).__name__
        row["seconds"] = round(time.monotonic()-start,2)
        with LOCK, OUT.open("a", encoding="utf8") as f:
            print(json.dumps(row, ensure_ascii=False, default=str), file=f)
        print(name, repeat, step, row.get("action"), row.get("tools"), row.get("error"), flush=True)


if __name__ == "__main__":
    from threading import Lock
    LOCK = Lock()
    assert parser.enabled()
    Base.metadata.create_all(engine)
    OUT = Path("/out") / (STRATEGY+"-"+sys.argv[1]+".jsonl")
    OUT.touch(exist_ok=False)
    names = sys.argv[3:] or list(CASES)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(run, [(n,i+1) for i in range(int(sys.argv[2])) for n in names]))
