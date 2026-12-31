"""Score frozen evidence IDs independently from the new-document probes."""
from pathlib import Path
import csv, json, math, statistics

root=Path("evals/rag/scale150")
def read_csv(p):
    with p.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))
def write(name,rows):
    with (root/name).open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=rows[0],lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
def load(name):
    return json.loads((root/name).read_bytes())
gold={r["id"]:(r["group"],r["query"],set(filter(None,r["v2_targets"].split("|"))))
      for r in read_csv(root.parent/"documents/v2.csv")}
probes=load("probes.json")
old={r["id"]:r["local"] for r in map(json.loads,(root.parent/"documents/ade/integrated/ad.jsonl").read_bytes().splitlines()) if r["group"]=="D"}
assert len(gold)==len(old)==150
prev=[]
summary=[]
details=[]
names={x["id"]:x["title"] for x in load("manifest.json")["items"]}
for n in (21,50,100,167):
    path=root/f"{n}.log"
    if not path.exists():break
    lines=path.read_text(encoding="utf8").splitlines()
    if not any("1 passed" in l for l in lines):break
    stats=next(json.loads(l[6:]) for l in lines if l.startswith("INDEX "))
    assert stats["questions"]==85 and stats["documents"]==n
    if n>21:
        docs=load(f"{n}.json")["items"]
        assert len(docs)==n-21 and docs[:len(prev)]==prev
        prev=docs
    extra={p["id"]:("new",p["query"],{p["target"]}) for p in probes if p["min_n"]<=n}
    test={**gold,**extra}
    rows=[json.loads(l[4:]) for l in lines if l.startswith("ROW ")]
    assert len(rows)==len(test) and {r["id"] for r in rows}==set(test)
    if n==21:assert all(r["local"]==old[r["id"]] for r in rows)
    for r in rows:
        key=r["id"]
        kind,q,t=test[key]
        hits=r["local"]
        h=r["hybrid"]
        assert len(hits)<=3
        details.append(dict(n=n,id=key,kind=kind,question=q,targets="|".join(sorted(t)),
            local="|".join(hits),hybrid="|".join(h),ms=r["ms"],
            first_new=next((names[x.split("::")[0]] for x in hits if x.startswith("scale-law-")),""),
            hit1=bool(t.intersection(hits[:1])),hit3=bool(t) and t.issubset(hits),
            hybrid_all=bool(t) and t.issubset(h),union_all=bool(t) and t.issubset(r["vector"]+r["bm25"]),
            rr=next((1/i for i,k in enumerate(hits,1) if k in t),0)))
    fixed=[r for r in details if r["n"]==n and r["id"] in gold]
    pos=[r for r in fixed if r["targets"]]
    neg=[r for r in fixed if not r["targets"]]
    assert (len(pos),len(neg))==(109,41)
    orig=[r for r in pos if r["kind"]=="expanded+"]
    new=[r for r in details if r["n"]==n and r["id"] in extra]
    single=[r for r in pos if r["kind"]=="single"]
    times=sorted(r["ms"] for r in fixed)
    def count(block,field="hit3"):
        return sum(bool(r[field]) for r in block)
    summary.append(dict(n=n,regulations=n-17,chunks=stats["chunks"],build_s=stats["seconds"],
        original1=count(orig,"hit1"),original3=count(orig),law1=count(single,"hit1"),law3=count(single),
        multi3=count([r for r in pos if r["kind"]=="multi"]),positive3=count(pos),
        union_all=count(pos,"union_all"),hybrid_all=count(pos,"hybrid_all"),
        lost_before=sum(not r["union_all"] and not r["hit3"] for r in pos),
        lost_fusion=sum(r["union_all"] and not r["hybrid_all"] and not r["hit3"] for r in pos),
        lost_after=sum(r["hybrid_all"] and not r["hit3"] for r in pos),
        mrr3=round(statistics.mean(r["rr"] for r in orig+single),4),
        negative_has_candidate=count(neg,"local"),mean_ms=round(statistics.mean(times)),p95_ms=round(times[math.ceil(.95*len(times))-1]),
        lost_vs_21=sum(b["hit3"] and not r["hit3"] for b,r in zip(details[:150],fixed) if b["id"]==r["id"]),
        gained_vs_21=sum(not b["hit3"] and r["hit3"] for b,r in zip(details[:150],fixed) if b["id"]==r["id"]),
        probes=len(new),new1=count(new,"hit1"),new3=count(new),common8=count([r for r in new if r["id"] in {p["id"] for p in probes[:8]}])))
    print(summary[-1])
if summary:
    write("summary.csv",summary)
    write("details.csv",details)
    base={r["id"]:r for r in details if r["n"]==21}
    changes=[r for r in details if r["id"] in gold and (r["hit3"]!=base[r["id"]]["hit3"] or (not r["targets"] and bool(r["local"])!=bool(base[r["id"]]["local"])))]
    if changes:write("changes.csv",changes)
