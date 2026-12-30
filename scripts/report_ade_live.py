"""Score live evidence results. Unavailable/invalid reviews never count as correct rejections."""
import csv
import json
import math
import argparse
from collections import Counter
from pathlib import Path
from statistics import mean, median

DOCS = Path(__file__).resolve().parents[1] / "evals/rag/documents"
OUT = DOCS / "ade"


def save(name, rows):
    with (OUT/name).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def summarize(group, scope, items):
    pos = [r for r in items if r["targets"]]
    neg = [r for r in items if not r["targets"]]
    times = sorted(r["ms"] for r in items)
    calls = [r for r in items if r["verdict"] != "skipped"]
    return dict(group=group, scope=scope, n=len(items), correct=sum(r["ok"] for r in items),
                positives=len(pos), hit=sum(r["ok"] for r in pos), negatives=len(neg),
                local_fp=sum(bool(r["local"]) for r in neg), fp=sum(bool(r["final"]) for r in neg),
                errors=sum(r["error"] for r in items), calls=len(calls),
                tokens=sum(r["tokens"] for r in items), input_tokens=sum(r["prompt"] for r in items),
                output_tokens=sum(r["completion"] for r in items), cache_hit=sum(r["cached"] for r in items),
                mean_ms=round(mean(times)), median_ms=round(median(times)),
                p95_ms=round(times[math.ceil(.95*len(times))-1]),
                local_ms=round(mean(r["ms"]-r["review_ms"] for r in items)),
                review_ms_per_call=round(mean(r["review_ms"] for r in calls)) if calls else 0)


def main():
    global OUT
    parser = argparse.ArgumentParser()
    parser.add_argument("--integrated", action="store_true")
    integrated = parser.parse_args().integrated
    groups = "AD" if integrated else "ADE"
    if integrated:
        OUT = DOCS / "ade/integrated"
    with (DOCS/"v2.csv").open(encoding="utf-8-sig") as f:
        gold = {r["id"]:r for r in csv.DictReader(f)}
    raw = list(map(json.loads,(OUT/("ad.jsonl" if integrated else "ade.jsonl")).read_bytes().splitlines()))
    assert len(raw) == len({(r["id"],r["group"]) for r in raw}) == 150 * len(groups)
    print("Models", Counter(r.get("model") for r in raw))
    print("Backend", Counter(r["backend"] for r in raw))
    print("Verdicts", Counter(r["verdict"] for r in raw))
    print("HTTP", Counter(r.get("http") for r in raw))
    print("Discrepancies", Counter(r["group"] for r in raw if not r["reproduced"]))
    if not integrated:
        print("Candidate mismatches",sum(len({tuple(r.get("hybrid",[])) for r in raw if r["id"]==key})>1 for key in gold))
    rows, summary = [], []
    for r in raw:
        item = gold[r["id"]]
        target = set(filter(None,item["v2_targets"].split("|")))
        usage = r.get("usage",{})
        error = r["status"]=="error" or r["verdict"] not in {"sufficient","insufficient","uncertain","skipped"}
        assert set(r["final"]) <= set(r["local"])
        def correct(hits):
            return target.issubset(hits) if target else not hits
        rows.append(dict(group=r["group"],id=r["id"],kind=item["group"],question=item["query"],
                         targets=item["v2_targets"],local="|".join(r["local"]),final="|".join(r["final"]),
                         local_ok=correct(r["local"]),ok=not error and correct(r["final"]),error=error,
                         verdict=r["verdict"],status=r["status"],tokens=usage.get("total_tokens",0),
                         prompt=usage.get("prompt_tokens",0),completion=usage.get("completion_tokens",0),
                         cached=usage.get("prompt_cache_hit_tokens",0),ms=r["ms"],review_ms=r["review_ms"]))
    for g in groups:
        block = [r for r in rows if r["group"]==g]
        assert len(block)==150
        for name,items in [("all",block),("text",[r for r in block if r["question"]]),
                           ("original",[r for r in block if r["id"].startswith("expanded-")]),
                           ("law",[r for r in block if r["id"].startswith("doc-")])]:
            summary.append(summarize(g,name,items))
        print(g,"misses",[r["id"] for r in block if not r["ok"]])
    save("details.csv",rows)
    save("summary.csv",summary)
    by_key = {(r["id"],r["group"]):r for r in rows}
    paired = []
    for key, item in gold.items():
        refs = [by_key[key,g] for g in groups]
        record = dict(id=key, question=item["query"], targets=item["v2_targets"])
        for r in refs:
            for col in ("local_ok","ok","verdict","tokens","ms"):
                record[r["group"]+"_"+col] = r[col]
        paired.append(record)
    save("paired.csv",paired)
    if integrated:
        with (OUT.parent/"details.csv").open(encoding="utf-8-sig") as f:
            old = {(r["id"],r["group"]):r for r in csv.DictReader(f)}
        comparison = []
        for key, r in by_key.items():
            prev = old[key]
            comparison.append(dict(id=r["id"], group=r["group"],
                same_local=r["local"]==prev["local"], same_final=r["final"]==prev["final"],
                old_ok=prev["ok"], new_ok=r["ok"], old_verdict=prev["verdict"], new_verdict=r["verdict"]))
        save("comparison.csv",comparison)
    for left,right in (("AD",) if integrated else ("AD","AE","DE")):
        pairs = [(by_key[k,left],by_key[k,right]) for k in gold if gold[k]["query"]]
        same = [(a,b) for a,b in pairs if a["local"] and a["local"]==b["local"]]
        print(left,right,"identical review inputs",len(same),
              "different evidence",sum(a["final"]!=b["final"] for a,b in same),
              "different scores",sum(a["ok"]!=b["ok"] for a,b in same))


if __name__ == "__main__":
    main()
