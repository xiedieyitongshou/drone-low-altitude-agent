"""Summarize a completed paired service regression using only its saved results."""

import csv
import json
import math
import statistics
import sys
from pathlib import Path


def read(path):
    return json.loads(path.read_bytes())


def confusion(rows, mode):
    positives = [r for r in rows if r["expected"]]
    tp = sum(bool(r[mode]) for r in positives)
    fp = sum(bool(r[mode]) for r in rows if not r["expected"])
    fn = len(positives) - tp
    tn = len(rows) - len(positives) - fp
    core = sum(bool(set(r[mode]).intersection(r["gold"])) for r in positives)
    return (
        tp,
        fn,
        fp,
        tn,
        core,
        f"{tp / (tp + fp):.1%}",
        f"{tp / len(positives):.1%}",
        f"{fn / len(positives):.1%}",
        f"{fp / (fp + tn):.1%}",
    )


def write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(rows)


def report(folder):
    groups = {}
    all_rows = {}
    for suite, size in (("original", 100), ("numeric", 48)):
        result = read(folder / f"{suite}-result.json")
        data = result["rows"]
        assert not result["failures"] and len(data) == size
        assert set(data) == set(read(folder / f"{suite}-reference.json"))
        assert not set(data).intersection(all_rows)
        assert all(all(r["checks"].values()) and len(r["ms"]) == result["rounds"] for r in data.values())
        groups["原库" if suite == "original" else "数值扩展"] = [
            r for r in data.values() if not r["business"]
        ]
        all_rows.update(data)
    groups["合计"] = [r for r in all_rows.values() if not r["business"]]
    business = [r for r in all_rows.values() if r["business"]]
    assert len(business) == 6 and len(groups["合计"]) == 142
    assert all(any(c.split("::")[0] == r["expected"] for c in r["on"]) for r in business)
    matrix = [["范围", "开关", "TP", "FN", "FP", "TN", "命中核心", "查准率", "查全率", "误杀率", "误放行率"]]
    for label, rows in groups.items():
        for mode in ("off", "on"):
            matrix.append([label, mode, *confusion(rows, mode)])
    write_csv(folder / "混淆矩阵.csv", matrix)
    details = [
        [
            "题号",
            "标注目标文档",
            "关闭时返回",
            "开启时返回",
            "开启后状态",
            "原因",
            "复核路径",
            "数值校验",
            "开启均值ms",
        ]
    ]
    for key, row in all_rows.items():
        details.append(
            [
                key,
                row["expected"],
                "、".join(row["off"]),
                "、".join(row["on"]),
                row["status"],
                row["reason"],
                row["route"],
                row["evidence"].get("decision", ""),
                round(statistics.mean(row["ms"]), 3),
            ]
        )
    write_csv(folder / "逐题回归.csv", details)
    lines = [
        "# E1+ 正式检索入口回归",
        "",
        (
            "隔离 Docker，2 vCPU，3 GiB，断网。两种开关关闭方式均对比改动前 BM25 镜像。"
            "各次独立建库生成的版本号排除在响应摘要之外。开启后对比归档 E1+ 的返回分片、分数、顺序、检索路径、过滤记录及操作建议。"
            "数值校验全部拒绝时，正式服务应返回 fallback。"
        ),
        "",
        "## 样本与结论",
        "",
        (
            "原库 17 篇，扩展副本另有 18 篇评测 FAQ。148 条请求在开关未设置、显式关闭和开启时均符合各自预期。"
            "其中 6 条业务请求单列，开启后 6/6 命中目标文档。其余按是否返回分片计分，另列核心证据命中。"
            "两组都关闭外部 LLM 复核，结果只反映固定样本。"
        ),
        "",
    ]
    for i, row in enumerate(matrix):
        lines.append("| " + " | ".join(map(str, row)) + " |")
        if not i:
            lines.append("|" + "---|" * len(row))
    questions = {k: r for k, r in all_rows.items() if not r["business"]}
    core = {
        mode: {k for k, r in questions.items() if set(r[mode]).intersection(r["gold"])}
        for mode in ("on", "off")
    }
    errors = {
        mode: {k for k, r in questions.items() if not r["expected"] and r[mode]} for mode in ("on", "off")
    }
    lines += [
        "",
        "## 开关前后的逐题变化",
        "",
        (
            f"保留核心命中 {len(core['on'] & core['off'])}/{len(core['off'])}，"
            f"新增 {len(core['on'] - core['off'])} 道，丢失 {len(core['off'] - core['on'])} 道。"
        ),
        "",
        "纠正的误放为 " + ("、".join(sorted(errors["off"] - errors["on"])) or "无") + "。",
        "",
        "新增的误放为 " + ("、".join(sorted(errors["on"] - errors["off"])) or "无") + "。",
        "",
        "开关对比使用 BM25 与完整 E1+。历史 E1 与 E1+ 的对照只改变数值校验，两次实验的基线不同。",
        "",
    ]
    misses = [
        k
        for k, r in all_rows.items()
        if not r["business"] and r["expected"] and not set(r["on"]).intersection(r["gold"])
    ]
    fp = [k for k, r in all_rows.items() if not r["business"] and not r["expected"] and r["on"]]
    lines.extend(
        [
            "",
            "开启后未命中核心正文的题号为 " + "、".join(misses) + "。",
            "",
            "开启后误放的题号为 " + "、".join(fp) + "。",
            "",
            "## 开启后的检索耗时",
            "",
            "逐题预热后串行复测，含索引读取、向量计算、复核和重试，排除模型冷启动、HTTP 和生成答案。",
            "",
            "| 范围 | 次数 | 均值 ms | P50 ms | P95 ms |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for name, group in [*groups.items(), ("全部请求", all_rows.values())]:
        times = sorted(t for r in group for t in r["ms"])
        lines.append(
            f"| {name} | {len(times)} | {statistics.mean(times):.2f} | {statistics.median(times):.2f} | {times[math.ceil(0.95 * len(times)) - 1]:.2f} |"
        )
    lines.extend(["", "[逐题回归](逐题回归.csv) · [混淆矩阵](混淆矩阵.csv)", ""])
    (folder / "回归报告.md").write_text("\n".join(lines), encoding="utf8")


if __name__ == "__main__":
    report(Path(sys.argv[1]))
