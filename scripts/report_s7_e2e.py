"""Score evidence returned by the production API, not text generation."""
import csv
import json
from math import ceil
from pathlib import Path
from statistics import mean, median
from collections import Counter

folder = Path("evals/rag/cn250/e2e")


def read(name):
    return [json.loads(line) for line in (folder/(name+".jsonl")).read_bytes().splitlines()]


def latency(xs):
    return dict(mean=round(mean(xs),2),median=round(median(xs),2),p95=sorted(xs)[ceil(.95*len(xs))-1])


def summarize(rows, labels):
    calls=[c for r in rows for c in r["calls"]]
    tokens=Counter()
    for call in calls:
        tokens.update({k:v for k,v in call.get("usage",{}).items() if isinstance(v,int)})
    data=[]
    for r in rows:
        gold=labels[r["id"]]
        t=set(filter(None,gold["target"].split("|")))
        def hit(ids):
            return bool(t.intersection(ids)) if gold["status"]=="mapped" else bool(t) and t.issubset(ids)
        data.append(dict(id=r["id"],question=gold["question"],positive=bool(t),gold=gold["target"],
                         same=gold["local"]=="|".join(r["local"]),before=hit(r["local"]),
                         after=hit(r["final"]),accepted=bool(r["final"]),final="|".join(r["final"]),
                         status=r["status"],verdict=r["verdict"],ms=r["ms"],review_ms=r["review_ms"],
                         tokens=sum(c.get("usage",{}).get("total_tokens",0) for c in r["calls"])))
    pos=[r for r in data if r["positive"]]
    neg=[r for r in data if not r["positive"]]
    info=dict(n=len(rows),http=Counter(r["http"] for r in rows),status=Counter(str(r["status"]) for r in rows),
              verdict=Counter(r["verdict"] for r in rows),positive=len(pos),negative=len(neg),
              same=sum(r["same"] for r in data),before=sum(r["before"] for r in pos),
              complete=sum(r["after"] for r in pos),positive_returned=sum(r["accepted"] for r in pos),
              negative_returned=sum(r["accepted"] for r in neg),
              negative_empty=sum(not r["accepted"] and r["status"] in ("fallback","success","skipped") for r in neg),
              time_ms=latency([r["ms"] for r in rows]),other_ms=latency([r["ms"]-r["review_ms"] for r in rows]),
              reviews=latency([r["review_ms"] for r in rows if r["review_ms"]]) if any(r["review_ms"] for r in rows) else None,
              calls=len(calls),models=Counter(str(c.get("model")) for c in calls),tokens=tokens)
    return info,data


def main():
    with (folder.parent/"adapted/details.csv").open(encoding="utf-8-sig") as f:
        labels={r["id"]:r for r in csv.DictReader(f)}
    summary={}
    for name in ("api","agent","hybrid/agent"):
        rows=read(name)
        assert len({r["id"] for r in rows})==len(rows)==(250 if name=="api" else 12)
        summary[name],data=summarize(rows,labels)
        if name!="api":
            summary[name]={k:v for k,v in summary[name].items() if k in
                           ("n","http","time_ms","calls","models","tokens","verdict")}
            summary[name]["runtime"]=Counter(str(r["runtime"]) for r in rows)
            data=[dict(id=r["id"],question=labels[r["id"]]["question"],intent=r["intent"],
                       runtime=r["runtime"],message=r["message"],verdict=r["verdict"],
                       returned="|".join(r["final"]),ms=r["ms"],tokens=d["tokens"])
                  for r,d in zip(rows,data,strict=True)]
        with (folder/(name+".csv")).open("w",encoding="utf-8-sig",newline="") as f:
            w=csv.DictWriter(f,fieldnames=data[0],lineterminator="\n")
            w.writeheader()
            w.writerows(data)
    usage={r["stage"]:r for r in read("usage")}
    for name,a,b in (("build","documents","indexed"),("online","start","api250"),("agent_run","api250","done"),("hybrid_run","start","done")):
        if name=="hybrid_run":
            usage={r["stage"]:r for r in read("hybrid/usage")}
        x,y=usage[a],usage[b]
        summary[name]=dict(elapsed=round(y["clock"]-x["clock"],2),db_mib=round(y["db_bytes"]/2**20,2),
            **{k:dict(cpu_s=round(y[k]["cpu_s"]-x[k]["cpu_s"],2),
                      end_mib=round(y[k]["memory"]/2**20,2),peak_to_date_mib=round(y[k]["peak"]/2**20,2))
               for k in ("app","pg")})
    (folder/"summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf8")
    print(summary)


if __name__=="__main__":
    main()
