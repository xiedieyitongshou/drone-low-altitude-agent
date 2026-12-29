# 关联口语问法参与首轮向量召回

[返回实验索引](../README.md) · [开关与部署](../../../rag-ef1b.md) · [逐题原库结果](original.jsonl) · [逐题数值扩展结果](numeric.jsonl)

**口语题的混合检索首位命中从 26/34 提高到 29/34。两组最终交给证据校验的输入逐题一致。** 该对照使用旧版检索。当前默认的单轮版已启用问法召回。

## 断网 Docker 对照

固定[200 个问题](../../../../evals/rag/llm_review/frozen.json)和[原库标签 K0](../../../../evals/rag/llm_review/labels.json)。144 题使用原库 17 条，56 题使用加入 18 条数值资料的临时副本。其中 104 题有答案，96 题应拒答。口语子集按原标注 `category=spoken` 选取，共 34 题。85 条关联问法在两组中均参与按需重排。

- 关闭时，向量通道使用现有切片向量。开启时，每个切片取原向量分数与其有效问法分数中的最大值，再执行原有加分和截取。两个检索通道按切片标识融合。权限、适用性、改写、重排和数值规则相同。
- 首轮排名在查询改写前采集。命中要求前 K 个不同切片中至少有一个标注切片。校验前结果包括改写和重排补救。开启后断言返回正文不含索引包装，两组对每阶段均检查切片去重。

| 指标 | 关闭 | 开启 |
|---|---:|---:|
| 首轮向量 Top 1 | 85/104 | 90/104 |
| 首轮向量 Top 3 | 96/104 | 96/104 |
| 首轮混合 Top 1 | 92/104 | 95/104 |
| 首轮混合 Top 3 / Top 10 | 96/104 | 96/104 |
| 口语题向量 Top 1 | 24/34 | 29/34 |
| 口语题混合 Top 1 | 26/34 | 29/34 |
| 口语题混合 Top 3 | 30/34 | 30/34 |
| 本地筛选后命中标注切片 | 91/104 | 91/104 |
| 本地误放行 / 误杀 / 答非所问 | 37 / 7 / 6 | 37 / 7 / 6 |
| 本地平均耗时 | 548.57 ms | 558.01 ms |
| 本地 P95 | 739.28 ms | 730.18 ms |

向量首位新增 7 题，丢失 V036、V148。混合首位新增 V011、V027、V028，无丢失。196 题的向量列表和 186 题的混合列表发生变化（含顺序变化）。上游排序变化未改变前三位的命中题集合，最终候选也未变化。不能据此推断更大知识库的表现。

2 核、4 GiB 上限，真实本地 BGE 编码和 ONNX 重排。每个题组先各预热一次，逐题交替先后顺序，每组每题一次。计时包含检索入口和本地筛选，排除建库、模型冷启动、远程校验和答案生成。平均差 9.44 ms，单轮不足以判断稳定的速度差异。

## 证据校验的历史回放

本次无外部请求，新增 API Token 为 0。以原问和有序的（切片 ID，去除包装后的正文）列表生成 SHA-256 摘要，逐一核对[历史输入摘要](historical-inputs.json)和[历史切片顺序](../llm-review-20261229/individual.csv)。摘要来自扩库实验 K0 本地检索原始记录，使用 Python `json.dumps([question, pairs], ensure_ascii=False)` 的 UTF-8 编码。

两组各 134 个非空输入均与历史原库输入一致，复用当时 DeepSeek 的判定。66 个空候选直接拒答。按历史结果回放，两组严格正确均为 187/200，误放行 0，误杀 11，答非所问 2。输入变化的非空样本会标记为 unknown。此处没有重新测量在线模型表现或耗时。

## 复算和重跑

在仓库根目录用 `python evals/rag/question_recall/report.py` 复算归档结果。重新运行时先设置宿主机的 `RAG_BGE_HOST_DIR`，选择全新输出目录。以下为 PowerShell 示例。

```powershell
$out = New-Item -ItemType Directory -Path "data/eval-reports/recall-$(Get-Date -Format yyyyMMdd-HHmmss)"
docker build --target rag-bge -t rag-recall-check:local .
foreach ($suite in 'original','numeric') {
    docker run --rm --network none --cpus 2 --memory 4g --tmpfs /app/data -w /app `
      -e PYTHONPATH=/app -e HF_HUB_OFFLINE=1 -e OMP_NUM_THREADS=2 `
      -v "${env:RAG_BGE_HOST_DIR}:/models:ro" -v "$PWD/data/knowledge/advice_rules.json:/published.json:ro" `
      -v "$($out.FullName):/out" --entrypoint python rag-recall-check:local evals/rag/question_recall/compare.py $suite
    if ($LASTEXITCODE -ne 0) { throw "Failed $suite" }
}
python evals/rag/question_recall/report.py $out.FullName
```
