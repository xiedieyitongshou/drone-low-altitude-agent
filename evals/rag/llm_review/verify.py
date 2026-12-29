"""Offline verification of the archived 3 x 3 RAG experiment. No API calls."""

import csv
import hashlib
import json
import statistics
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPORT = HERE.parents[2] / "docs/evidence/rag-optimization/llm-review-20261229"


def read(path):
    return json.loads(path.read_bytes())


def rows(name):
    with (REPORT / name).open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def check(ok, message):
    if not ok:
        raise ValueError(message)


def fingerprint(obj):
    # Original Windows fixtures were serialized with CRLF and no final newline.
    raw = json.dumps(obj, ensure_ascii=False, indent=2).replace("\n", "\r\n")
    return hashlib.sha256(raw.encode()).hexdigest()


def verify():
    questions = read(HERE / "frozen.json")
    ids = {q["id"] for q in questions}
    extra = read(HERE / "extra.json")
    labels = read(HERE / "labels.json")
    hashes = read(HERE / "hashes.json")
    check(len(ids) == len(questions) == 200, "question coverage")
    check(len({x["id"] for x in extra}) == len(extra) == 200, "knowledge coverage")
    for v, n in (("K0", 0), ("K1", 50), ("K2", 200)):
        check(set(labels[v]) == ids, v)
        for name, data in (("extra", extra[:n]), ("labels", labels[v]), ("frozen", questions)):
            check(fingerprint(data) == hashes[v][name + ".json"], (v, name))

    records = rows("individual.csv")
    totals = rows("results.csv")
    cloud = read(REPORT / "cloud-counts.json")
    groups = {v + g for v in labels for g in "BCD"}
    check(len(records) == 1800 and len(totals) == 9, "experiment size")
    check({r["group"] for r in totals} == groups == set(cloud), "group coverage")
    details = {(r["group"], r["case_id"]): r for r in records}
    check(len(details) == len(records), "duplicate result")
    for result in totals:
        group = result["group"]
        gold = labels[group[:2]]
        counts = Counter()
        times = []
        check(set(cloud[group].values()) == {200}, group)
        for i in ids:
            r = details[group, i]
            returned = set(filter(None, r["chunks"].split("|")))
            base = details[group[:2] + "B", i]["chunks"].split("|")
            check(returned.issubset(base), (group, i, "unexpected selection"))
            if gold[i]["expected"]:
                label = "off_target" if returned else "false_reject"
                if returned.intersection(gold[i]["evidence"]):
                    label = "core"
            else:
                label = "false_accept" if returned else "correct_reject"
            check(label == r["label"], (group, i, label))
            counts[label] += 1
            for key in ("calls", "prompt_tokens", "completion_tokens", "total_tokens",
                        "prompt_cache_hit_tokens", "reasoning", "truncated", "missing_usage"):
                counts[key] += int(r[key])
            check(int(r["prompt_tokens"]) + int(r["completion_tokens"]) == int(r["total_tokens"]), i)
            times.append(float(r["latency_ms"]))
        for key, value in counts.items():
            check(value == int(result[key]), (group, key))
        tp = counts["core"] + counts["off_target"]
        positive = tp + counts["false_reject"]
        metrics = dict(positive=positive, strict=(counts["core"] + counts["correct_reject"]) / 2,
                       decision=(tp + counts["correct_reject"]) / 2,
                       precision=100 * tp / (tp + counts["false_accept"]), recall=100 * tp / positive,
                       mean=statistics.mean(times), p50=statistics.median(times), p95=sorted(times)[189])
        for key, value in metrics.items():
            check(abs(value - float(result[key])) <= .006, (group, key))
    serial = rows("serial.csv")
    check(len(serial) == 120, "serial replay count")
    check({(r["level"], r["id"]) for r in serial} ==
          {(v, i) for v in labels for i in ids if int(i[1:]) % 5 == 2}, "serial coverage")
    for r in serial:
        check(details[r["level"] + "B", r["id"]]["chunks"] == r["chunks"], r["id"])
    print("Verified 200 inputs, 9 groups, 1800 decisions and 120 serial retrievals.")


if __name__ == "__main__":
    verify()
