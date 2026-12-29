"""Score offline paired retrievals; replay a prior decision only for exact input matches."""
import csv
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
REPORT = ROOT / "docs/evidence/rag-optimization/question-recall"
DATA = ROOT / "evals/rag/llm_review"


def read(path):
    return json.loads(path.read_bytes())


def label(gold, chunks):
    if not gold["expected"]:
        return "false_accept" if chunks else "correct_reject"
    if not chunks:
        return "false_reject"
    return "core" if set(gold["evidence"]).intersection(chunks) else "off_target"


def main(folder):
    cases = {r["id"]: r for r in read(DATA / "frozen.json")}
    gold = read(DATA / "labels.json")["K0"]
    hashes = read(REPORT / "historical-inputs.json")
    with (REPORT.parent / "llm-review-20261229/individual.csv").open(encoding="utf-8-sig") as file:
        history = {(r["group"], r["case_id"]): r for r in csv.DictReader(file)}
    rows = {}
    for suite in ("original", "numeric"):
        for line in (folder / (suite + ".jsonl")).read_bytes().splitlines():
            r = json.loads(line)
            i = r["id"]
            assert cases[i]["suite"] == suite and (i, r["on"]) not in rows
            for f in ("vector", "hybrid", "local"):
                assert len(r[f]) == len(set(r[f]))
            previous = history["K0B", i]["chunks"].split("|") if history["K0B", i]["chunks"] else []
            if not r["local"]:
                replay = []
            elif r["review_input"] == hashes[i] and previous == r["local"]:
                replay = list(filter(None, history["K0C", i]["chunks"].split("|")))
                assert set(replay) <= set(previous)
            else:
                replay = None
            r["local_label"] = label(gold[i], r["local"])
            r["replay"] = "unknown" if replay is None else label(gold[i], replay)
            rows[i, r["on"]] = r
    assert len(rows) == 400 and len(cases) == 200
    for on in (False, True):
        group = [rows[i, on] for i in cases]
        times = sorted(r["local_ms"] for r in group)
        print("on" if on else "off", "mean/p95 ms", round(statistics.mean(times), 2), times[189])
        for field in ("local_label", "replay"):
            print(field, Counter(r[field] for r in group))
    for f in ("vector", "hybrid", "local", "review_input"):
        changed = [i for i in cases if rows[i, False][f] != rows[i, True][f]]
        print(f, "changed", len(changed), changed if len(changed) < 20 else "")
    for category in (None, "spoken"):
        positive = [i for i in cases if gold[i]["expected"] and
                    (not category or cases[i]["category"] == category)]
        print(category or "all", len(positive))
        for field in ("vector", "hybrid"):
            for k in (1, 3, 10):
                a, b = [{i for i in positive if set(rows[i, on][field][:k]).intersection(gold[i]["evidence"])}
                        for on in (False, True)]
                print(field, k, len(a), len(b), "gained", sorted(b-a), "lost", sorted(a-b))
    print("unmatched historical inputs", [k for k, v in rows.items() if v["replay"] == "unknown"])


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else REPORT)
