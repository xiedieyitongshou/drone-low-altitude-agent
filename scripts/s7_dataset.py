"""Build the S7 retrieval benchmark before evaluation, without using rankings."""
import csv
import json
from pathlib import Path

root = Path("evals/rag/cn250")
out = root / "adapted"


def build():
    with (root / "labels.csv").open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    chunks = json.loads((root / "chunks.json").read_bytes())
    new = []
    for line in (out / "new.txt").read_text(encoding="utf8").splitlines():
        kind, refs, question = line.split(" ", 2)
        keys = refs.replace(":", "::chunk-").split("|")
        new.append((kind, question, "|".join(keys), " || ".join(chunks[k] for k in keys)))
    for probe in json.loads((root.parent / "scale150/probes.json").read_bytes()):
        if int(probe["id"][4:]) in (9,13,17,21,29,41,51,61,91,111):
            new.append(("法规", probe["query"], probe["target"], probe["anchor"]))
    slots = [r for r in rows if r["status"] in ("missing_case", "unconfirmed_guide")]
    assert len(slots) == len(new) == 55
    for r in rows:
        r["old_id"] = r["id"]
    for i, (r, (kind, question, target, evidence)) in enumerate(zip(slots, new), 1):
        r.update(id=f"s7-{i:03}", kind=kind, question=question, targets=target,
                 status="replacement", cn_targets=target, cn_text=evidence, positive="True")
    assert len({r["id"] for r in rows}) == 250
    assert sum(bool(r["cn_targets"]) for r in rows) == 189
    with (out / "labels.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=rows[0], lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    build()
