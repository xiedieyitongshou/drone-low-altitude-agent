"""Recompute archived CSVs in isolation, or prepare a fresh Docker workspace."""
import argparse
import csv
import gzip
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
ARCHIVE = ROOT / "docs/evidence/rag-optimization/multi-query-20261226"
STAGES = {
    "eabcd-20261226-022645": "groups.py",
    "e-e-20261226-115557": "groups.py",
    "e-ef-20261226-132813": "report.py",
    "ef123-20261226-143358": "report.py",
}


def prepare(folder, replay):
    questions = HERE / "questions.json"
    if hashlib.sha256(questions.read_bytes()).hexdigest() != (
        "26c935bcd8dc1eee7ec0e0bc8e2ca79daa3cbacb698ec92fc412fbd07bf38210"
    ):
        raise ValueError("Frozen question set changed")
    for name, script in STAGES.items():
        dest = folder / name
        shutil.copytree(HERE / name, dest)
        shutil.copyfile(questions, dest / questions.name)
        if not replay:
            continue
        stage = ARCHIVE / name
        data = dest / "run2"
        data.mkdir()
        for f in (stage / "run2").iterdir():
            if f.suffix == ".gz":
                (data / f.stem).write_bytes(gzip.decompress(f.read_bytes()))
            else:
                shutil.copyfile(f, data / f.name)
        subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(dest / script)],
            cwd=ROOT, check=True, stdout=subprocess.DEVNULL,
        )
        files = sorted(dest.glob("*.csv"))
        if not files or {f.name for f in files} != {f.name for f in stage.glob("*.csv")}:
            raise ValueError(f"Unexpected report set in {stage}")
        for f in files:
            with f.open(encoding="utf-8-sig", newline="") as a, (stage / f.name).open(
                encoding="utf-8-sig", newline=""
            ) as b:
                if list(csv.reader(a)) != list(csv.reader(b)):
                    raise ValueError(f"Report mismatch in {stage / f.name}")
        print(f"{name}: {len(files)} CSVs verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", type=Path, help="New directory for fresh Docker runs")
    args = parser.parse_args()
    if args.prepare:
        args.prepare.mkdir(parents=True, exist_ok=False)
        prepare(args.prepare.resolve(), False)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            prepare(Path(tmp), True)
