"""Verify paired results and combine historical and new evidence reviews without network access."""
import csv
import json
import math
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ARCHIVE = ROOT / "docs/evidence/rag-optimization"
GOLD = ROOT / "evals/rag/llm_review"


def read(path):
    return json.loads(path.read_bytes())


def lines(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def label(gold, ids):
    if not gold["expected"]:
        return "false_accept" if ids else "correct_reject"
    if not ids:
        return "false_reject"
    return "core" if set(ids).intersection(gold["evidence"]) else "off_target"


def summarize(rows):
    local = Counter(r["before"] for r in rows)
    final = Counter(r["after"] for r in rows)
    print("local", local, "final", final)
    print("strict %", (final["core"] + final["correct_reject"]) / len(rows) * 100)
    print("sources", Counter(r["source"] for r in rows), "tokens", sum(r["tokens"] for r in rows),
          "attempts", Counter(r["attempts"] for r in rows), "expanded", sum(r["expanded"] for r in rows))
    print("first round", {k: sum(r[k] for r in rows) for k in ("hybrid1", "hybrid3", "local1")})
    for key in ("local_ms", "review_ms", "total_ms"):
        times = sorted(r[key] for r in rows)
        print(key, "mean/p50/p95", round(statistics.mean(times), 2), round(statistics.median(times), 2),
              round(times[math.ceil(0.95 * len(times)) - 1], 2))


def main(folder):
    cases = {r["id"]: r for r in read(GOLD / "frozen.json")}
    gold = read(GOLD / "labels.json")["K0"]
    hashes = read(ARCHIVE / "question-recall/historical-inputs.json")
    with (ARCHIVE / "llm-review-20261229/individual.csv").open(encoding="utf-8-sig") as source:
        old = {(r["case_id"], r["group"]): r for r in csv.DictReader(source)}
    rows = {}
    for suite in ("original", "numeric"):
        live = {r["id"]: r for r in lines(folder / (suite + ".reviews"))}
        for row in lines(folder / (suite + ".jsonl")):
            i, on = row["id"], row["on"]
            assert (i, on) not in rows and cases[i]["suite"] == suite
            assert on or row["review_input"] == hashes[i]
            assert not on or row["attempts"] == 1
            for field in ("vector", "hybrid", "local"):
                assert len(row[field]) == len(set(row[field]))
            if not row["local"]:
                source, ids, tokens, ms = "empty", [], 0, 0
            elif row["review_input"] == hashes[i]:
                base, verified = old[i, "K0B"], old[i, "K0C"]
                assert base["chunks"].split("|") == row["local"]
                source, ids = "history", list(filter(None, verified["chunks"].split("|")))
                tokens = int(verified["total_tokens"])
                ms = float(verified["latency_ms"]) - float(base["latency_ms"])
            else:
                review = live.pop(i)
                assert on and review["digest"] == row["review_input"]
                source, ids, tokens, ms = "live", review["final"], review["tokens"], review["ms"]
                if review["verdict"] not in ("sufficient", "insufficient", "uncertain"):
                    source = "error"
            assert set(ids) <= set(row["local"])
            def hit(chunks):
                return label(gold[i], chunks) == "core"
            rows[i, on] = dict(
                id=i, on=on, before=label(gold[i], row["local"]),
                after=label(gold[i], ids) if source != "error" else "error",
                hybrid1=hit(row["hybrid"][:1]), hybrid3=hit(row["hybrid"][:3]), local1=hit(row["local"][:1]),
                attempts=row["attempts"], expanded=row["expanded"], source=source, tokens=tokens,
                local_ms=row["local_ms"], review_ms=ms, total_ms=row["local_ms"] + ms,
            )
        assert not live
    assert len(rows) == 400
    for on in (False, True):
        print("single_pass" if on else "previous")
        summarize([rows[i, on] for i in cases])
    for i in cases:
        a, b = rows[i, False], rows[i, True]
        if a["after"] != b["after"]:
            print(i, a["after"], "->", b["after"])
    for category in ("spoken", "threshold", "numeric_missing"):
        group = [i for i in cases if cases[i]["category"] == category]
        print(category, len(group), [Counter(rows[i, on]["after"] for i in group) for on in (False, True)])


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else ARCHIVE / "single-pass")
