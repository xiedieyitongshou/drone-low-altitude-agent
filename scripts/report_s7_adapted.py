"""Audit frozen relevance labels and score the isolated S7 run."""
import csv
import json
from pathlib import Path
from statistics import mean

base = Path("evals/rag/cn250")
out = base / "adapted"


def read(path):
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def save(name, rows):
    with (out / name).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def unpack(path, prefix):
    with path.open(encoding="utf-8-sig") as f:
        return [json.loads(line[len(prefix):]) for line in f if line.startswith(prefix)]


def docs(keys):
    return {k.split("::")[0] for k in keys}


def audit():
    old = read(base / "labels.csv")
    labels = read(out / "labels.csv")
    answers = read(out / "answer_points.csv")
    assert [r["id"] for r in answers] == [r["id"] for r in labels if r["status"]=="replacement"]
    assert all(r["参考答案要点"].strip() for r in answers)
    gold = {}
    for item in unpack(out / "run.log", "GOLD "):
        gold.update(item)
    sources = {}
    for path in (base/"library.json", base/"reduced.json", base.parent/"documents/library.json",
                 Path("data/knowledge/advice_rules.json")):
        for item in json.loads(path.read_bytes())["items"]:
            sources[item["id"]] = item["title"]
    assert len(sources) == 219
    evidence = []
    for prev, row in zip(old, labels, strict=True):
        assert row["old_id"] == prev["id"]
        if row["status"] != "replacement":
            assert all(row[k] == v for k,v in prev.items())
        else:
            assert prev["status"] in ("unconfirmed_guide","missing_case")
        keys = list(filter(None, row["cn_targets"].split("|")))
        assert bool(keys) == (row["positive"] == "True")
        rule = "none" if not keys else "any" if row["status"] == "mapped" else "all"
        parts = row["cn_text"].split(" || ")
        if row["status"] == "replacement":
            assert len(parts) == len(keys)
        for i, key in enumerate(keys):
            assert gold[key].strip()
            if row["status"] == "replacement":
                assert parts[i] in gold[key].split("片段: ",1)[1].split("\n知识类型:")[0], key
            evidence.append(dict(id=row["id"], question=row["question"], rule=rule, key=key,
                                 title=sources[key.split("::")[0]],
                                 text="\n".join(line.rstrip() for line in gold[key].split("\n"))))
    assert len(gold) == 142 and len(docs(gold)) == 98
    print("gold", len(gold), len(docs(gold)))
    save("evidence.csv", evidence)
    return labels


def score(label, run, previous):
    assert label["id"] == run["id"]
    targets = set(filter(None, label["cn_targets"].split("|")))
    hits = run["local"]
    assert len(hits) <= 3
    def match(keys):
        if label["status"] == "mapped":
            return bool(targets.intersection(keys))
        return bool(targets) and targets.issubset(keys)
    rank = next((i for i,k in enumerate(hits,1) if k in targets), 0)
    return dict(id=label["id"], kind=label["kind"], status=label["status"],
                question=label["question"], target=label["cn_targets"], local="|".join(hits),
                same=hits == previous["local"] if label["id"] == previous["id"] else None,
                union=match(run["bm25"]+run["vector"]), hybrid=match(run["hybrid"]),
                first=rank==1, any3=bool(rank), complete=match(hits), doc3=bool(docs(targets)&docs(hits)),
                rr=1/rank if rank else 0, ms=run["ms"])


def summarize(name, rows):
    pos = [r for r in rows if r["target"]]
    neg = [r for r in rows if not r["target"]]
    return dict(scope=name, positive=len(pos), negative=len(neg),
                **{key:sum(r[key] for r in pos) for key in ("first","any3","complete","doc3","union","hybrid")},
                mrr3=round(mean(r["rr"] for r in pos),4) if pos else "",
                neg_candidates=sum(bool(r["local"]) for r in neg),
                mean_ms=round(mean(r["ms"] for r in rows),1))


def main():
    labels = audit()
    log = out/"run.log"
    assert "1 passed" in log.read_text(encoding="utf-8-sig")
    results = [score(*triple) for triple in zip(labels, unpack(log,"ROW "), unpack(base/"S7.log","ROW "), strict=True)]
    assert len(results) == 250
    save("details.csv", results)
    new = [r for r in results if r["status"] == "replacement"]
    old = [r for r in results if r["status"] != "replacement"]
    assert len(new) == 55
    print("same top3",sum(r["same"] for r in old))
    groups = {"all":results, "unchanged":old, "replacements":new,
              "text_only":[r for r in results if r["question"]]}
    for kind in dict.fromkeys(r["kind"] for r in new):
        groups[kind] = [r for r in new if r["kind"] == kind]
    save("summary.csv", [summarize(k,v) for k,v in groups.items()])


if __name__ == "__main__":
    main()
