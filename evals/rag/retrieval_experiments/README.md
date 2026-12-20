# RAG 检索实验归档与复算

[五轮实验与结果](../../../docs/evidence/rag-optimization/README.md) · [E1](rag-e1-20261220/evidence.py) · [E1+](rag-e1plus-20261220/bound_evidence.py) · [独立规则测试](rag-e1plus-20261220/test_binding.py)

本目录仅用于离线评测。服务不会自动加载实验脚本、别名或额外 FAQ。历史评测使用归档前的项目版本 `1fee9ab`，归档提交包含复算所需的项目文件。若检出更新代码后来源校验失败，请在归档提交上复算。

## 直接复算已保存的结果

在仓库根目录使用 Python 3.11 标准库运行，保留 Python 的断言检查。无需模型、数据库、联网或 Docker。

```powershell
python -B -X utf8 evals/rag/retrieval_experiments/verify.py
```

脚本在临时目录还原各轮输入、候选记录和计时，检查源文件哈希，运行规则测试，从项目参数重新生成数值样本，再逐轮重新统计。16 份 CSV 逐字节核对，另对比 A/B/C 及后续各轮的结构化汇总。只在临时副本中按历史哈希匹配 LF 或 CRLF。历史实验各阶段目录有相对路径依赖，复算时请使用统一入口。

如需保留解压后的记录、重新生成的分片审计表和 Docker 运行目录，指定一个尚不存在的输出目录。下例使用已被 Git 忽略的评测目录。

```powershell
python -B -X utf8 evals/rag/retrieval_experiments/verify.py --output data/eval-reports/restored-20261220
```

输出位于指定目录下的 `data/eval-reports/`。复算使用历史模型输出，不会重新测量时延。

## 评测输入与记录

- [初始 50 条](bge-small-zh-20261220/cases.json)供检索器与 A/B/C 两轮共同使用。
- [困难样本配对表](rag-bcde-20261220/pairs.tsv)给出 25 对正负题。[冻结的 100 条](rag-bcde-20261220/frozen.json)已包含初始 50 条，含预先确定的目标证据和干扰分片。[目录](rag-bcde-20261220/catalog.json)按 1 起始编号，[归一化词表](rag-bcde-20261220/aliases.json)供 E 及后续方案使用。
- [48 条数值题](rag-e1-20261220/numeric.json)包含 40 道正题、8 道同主题干扰题。[临时 FAQ](rag-e1-20261220/extra-docs.json)与[来源清单](rag-e1-20261220/provenance.json)记录了内置配置值及对应代码。合计 148 条请求。
- 各阶段的 `*-cases.json.gz` 与 `*-timings.json.gz` 保存逐题候选和逐次耗时。前两轮中两种存储模式的候选逐字节一致，只保存一份，两种计时分别保留。扩展库只保留分析需要的[分片编号与正文](../../../docs/evidence/rag-optimization/rag-e1-20261220/passages.json)，不包含索引。
- 原检索状态 `status` 记录过滤前结果。核对 E1 和 E1+ 时看 `returned`、`gate_decision` 和 `removed`。候选、分数与耗时可在还原目录的 `results/` 内检查。

## 在 Docker 中重新调用模型

另行推理需提供原实验镜像、对应版本的已发布知识库及本地模型。可核对[原库运行信息](../../../docs/evidence/rag-optimization/rag-e1plus-20261220/original-runtime.json)中的镜像 ID、模型摘要、代码摘要、语料版本及哈希。仓库没有附带镜像、权重、发布索引或其他项目源文件。仅靠克隆可复算历史结果，无法重建完全相同的推理环境。

- `-Knowledge` 指向含 `advice_rules.json` 和已发布 `index/` 的目录。使用原始版本 `static-c46bf0615c5b4b54877301f88e06a66c`。不要用实验数据覆盖服务索引。
- 首轮 `-ModelDir` 指向 BGE-small-zh-v1.5 权重目录。其余各轮 `-Opinion` 指向舆情项目的 backend 目录，包含 `data/models/embedding`、`data/models/reranker` 和 `app/services/semantic_models.py`。重排使用 BGE-reranker-base 的量化 ONNX 权重。
- 每个 `replay.ps1` 从还原后的目录运行。容器断网、只读挂载输入，使用 2 vCPU 和 3 GiB 内存。两轮数值实验需分别运行 original、numeric，每轮三次计时，串行执行。初始样本生成脚本依赖历史工具回放，困难题生成脚本依赖原发布分片，复算及模型对照均直接使用归档的冻结输入。

下例从还原的 E1+ 目录复制运行脚本到同级新目录，前序基线保持原位。在 PowerShell 中先将环境变量 `OPINION_BACKEND` 设为对应的本地 backend 路径。

```powershell
$ErrorActionPreference = 'Stop'
$root = 'data/eval-reports/restored-20261220/data/eval-reports'
$baseline = Join-Path $root 'rag-e1plus-20261220'
$run = New-Item -ItemType Directory -Path (Join-Path $root 'binding-rerun')
Get-ChildItem -LiteralPath $baseline -File | Copy-Item -Destination $run.FullName
foreach ($suite in @('original', 'numeric')) {
    & (Join-Path $run.FullName 'replay.ps1') -Knowledge ./data/knowledge -Opinion $env:OPINION_BACKEND -Suite $suite
}
python -B -X utf8 (Join-Path $run.FullName 'analyze.py')
```

新结果写入 `binding-rerun/results/`。脚本会核验原 E1 轨迹、相同候选和模型摘要。若本地依赖发生变化，应单独说明差异，避免把不同环境的结果当作同一轮计时。
