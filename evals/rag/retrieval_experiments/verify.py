"""Recreate the frozen experiment layout and check saved results without Docker."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
REPORTS = PROJECT / "docs/evidence/rag-optimization"
BGE, ABC, BCDE, E1, PLUS = (
    prefix + "-20261220"
    for prefix in ("bge-small-zh", "rag-abc-reranker", "rag-bcde", "rag-e1", "rag-e1plus")
)
STAGES = (BGE, ABC, BCDE, E1, PLUS)


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def restore_sources(work):
    # Original checkout contained both CRLF and LF. Match recorded bytes in the copy only.
    sources = read(HERE / E1 / "provenance.json")["sources"]
    sources["data/knowledge/advice_rules.json"] = read(
        REPORTS / PLUS / "original-runtime.json"
    )["corpus_sha256"]
    for name, expected in sources.items():
        if name not in {"app/rules/mission_profiles.py", "app/rules/cruise.py",
                        "app/schemas/recommendation.py", "data/knowledge/advice_rules.json"}:
            raise ValueError(name)
        lf = (PROJECT / name).read_bytes().replace(b"\r\n", b"\n")
        for data in (lf, lf.replace(b"\n", b"\r\n")):
            if hashlib.sha256(data).hexdigest() == expected:
                target = work / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                break
        else:
            raise ValueError(f"Source changed since the evaluation: {name}. Use the archive commit.")


def restore(work):
    restore_sources(work)
    runs = work / "data/eval-reports"
    for stage in STAGES:
        folder = runs / stage
        out = folder / "results"
        out.mkdir(parents=True)
        for f in (HERE / stage).iterdir():
            if f.is_file() and f.suffix != ".md":
                shutil.copyfile(f, folder / f.name)
        for f in (REPORTS / stage).iterdir():
            if f.suffix == ".gz":
                (out / f.stem).write_bytes(gzip.decompress(f.read_bytes()))
            elif f.name.endswith(("-runtime.json", "-summary.json", "threshold-inputs.json")):
                shutil.copyfile(f, out / f.name)
        if stage in (BGE, ABC):
            # The two storage modes produced byte-identical candidate traces.
            shutil.copyfile(out / "bind-cases.json", out / "tmpfs-cases.json")
        if stage == ABC:
            shutil.copyfile(runs / BGE / "cases.json", folder / "cases.json")
        if stage in (E1, PLUS):
            shutil.copyfile(REPORTS / E1 / "passages.json", out / "numeric-documents.json")
    return runs


def run(folder, name):
    subprocess.run([sys.executable, "-B", "-X", "utf8", name], cwd=folder, check=True,
                   stdout=subprocess.DEVNULL)


def verify(work):
    runs = restore(work)
    run(runs / PLUS, "test_binding.py")
    run(runs / E1, "make_numeric.py")
    run(runs / E1, "postcheck.py")
    for stage in STAGES:
        folder = runs / stage
        run(folder, "summarize.py" if stage in (BGE, ABC) else "analyze.py")
        files = sorted((REPORTS / stage).glob("*.csv"))
        if not files:
            raise ValueError(f"No expected CSV files for {stage}")
        for expected in files:
            if (folder / "results" / expected.name).read_bytes() != expected.read_bytes():
                raise ValueError(f"Recomputed CSV mismatch: {expected.name}")
        for name in ("summary.json", "tmpfs-metrics.json"):
            expected = REPORTS / stage / name
            if expected.exists() and read(expected) != read(folder / "results" / name):
                raise ValueError(f"Recomputed summary mismatch: {stage}/{name}")
        print(f"{stage}: verified {len(files)} CSVs")
    print("All five stages verified. No new model inference.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Keep an isolated copy in a new directory")
    args = parser.parse_args()
    if args.output:
        work = args.output.resolve()
        work.mkdir(parents=True, exist_ok=False)
        verify(work)
        print(work / "data/eval-reports")
    else:
        with tempfile.TemporaryDirectory(prefix="rag-check-") as directory:
            verify(Path(directory))
