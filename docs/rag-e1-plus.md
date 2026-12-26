# 正式检索中的 E1+

[检索入口](../app/services/advice_retriever.py) · [离线实验依据](evidence/rag-optimization/README.md) · [数值证据规则](../app/services/rag_evidence.py)

## 行为与边界

`RAG_E1_PLUS_ENABLED` 默认为关闭。下文假定 [E-F1-B](rag-ef1b.md) 的独立开关处于关闭状态，若同时开启则优先 E-F1-B。未设置、`false` 或无法识别的值都沿用已有检索器和可选 LLM 复核。设为 `true` 时，正式检索入口优先选择本地 BGE 混合召回。无需改变 `KNOWLEDGE_RETRIEVER`。开关只控制知识检索，其他需要 LLM 的功能仍遵循原配置。

1. 从本次请求锁定的已发布快照读取分片。使用 BGE-small-zh-v1.5 在 CPU 上计算 512 维向量。文档向量按快照缓存在进程内，查询向量带检索指令。首个请求需要加载模型和编码文档，发布新版本后重新编码。现有索引不会因开启 E1+ 被替换。
2. 用[同义词表](../app/services/rag_aliases.json)处理原问的副本。沿用 BM25、向量、元数据 45%、45%、10% 的混合权重。可见性、适用性、地区、预警、置信度等过滤保留。
3. 有原问时先按规则审核，两轮均无结果才用 BGE-reranker-base 量化 ONNX 版本依次检查候选。优先使用第一轮，保留最优且分数至少 0.50 的一条。型号约束仍生效，不调用 DeepSeek 复核。
4. 只对最终 Top K 做数值充分性校验。使用未归一化原问判断指标和限定词，只取分片正文作为证据。过滤后不补位。全部被过滤时，返回空列表、`fallback` 及 `insufficient_numeric_evidence`。无原问的业务请求跳过词面复核、重排补救和数值检查。
5. 最终仍执行临时撤回与暂停复查。排障时看 `retrieval_metadata.pipeline`、`rerank_pool` 和 `evidence_check`。每轮的 `attempts` 记录充分性校验前的检索过程。

数值检查只验证已识别的指标、单位类别和部分限定词。对跨分句省略、陌生指标和非数值问题仍可能误放。启用后如模型缺失或推理失败，检索返回 `error` 和 `bge_unavailable`，不切到模拟向量或外部接口。

## 可选运行环境

普通 API 镜像不需要模型依赖。以下为将来启用时的操作示例，当前默认 Compose 文件不加载扩展。先准备本地模型根目录，包含 `embedding/model.safetensors`、`reranker/onnx/model_quantized.onnx` 和各自的分词器、配置文件。可对照[实验版本及文件摘要](evidence/rag-optimization/rag-e1plus-20261220/original-runtime.json)。

从仓库根目录执行，以下示例需要联网构建镜像。扩展文件把 `RAG_BGE_HOST_DIR` 只读挂载到容器内的 `/models`。直接运行 Python 时可用 `RAG_BGE_MODEL_DIR` 指定模型目录。

```powershell
$env:RAG_BGE_HOST_DIR = (Resolve-Path -LiteralPath '../public-opinion-analysis-refactor/backend/data/models').Path
docker build -t drone-rag-base:local .
docker compose -f docker-compose.yml -f docker-compose.rag-e1-plus.yml build app
$env:RAG_E1_PLUS_ENABLED = 'true'
docker compose -f docker-compose.yml -f docker-compose.rag-e1-plus.yml up -d --no-deps app
```

回退时将当前终端中的开关改为 `false`，重新执行上述最后一条命令。也可以直接用原 Compose 文件和标准镜像恢复。替换本地模型文件后应重启对应进程以清空缓存。

## 148 条隔离回归

在带有[历史评测镜像和知识库](../evals/rag/retrieval_experiments/README.md)的 Windows 开发机上，从项目根目录运行。输出目录需为新目录。

```powershell
.\scripts\rag_e1_plus_regression.ps1 -Models ../public-opinion-analysis-refactor/backend/data/models -Output data/eval-reports/e1-plus-check
```

脚本在断网容器中使用只读的 17 篇已发布语料，在内存盘建立独立索引。48 条数值请求单独使用包含 18 条评测 FAQ 的副本。先用原镜像记录旧响应摘要，再挂载当前应用代码调用同一个正式函数。没有替换检索器、审核函数或模型返回。未设置与显式关闭对比旧版 BM25，比较时移除每轮临时发布生成的随机版本号。开启后核对归档 E1+ 的分片、分数、复核路径、过滤原因及操作建议。原型在服务返回后过滤，正式流程在返回前处理，全部拦截时必须返回兜底状态。

计时前预热所有样本。模型线程按历史实验设为 2 个算子内线程、1 个算子间线程，仅影响实验容器。默认三轮。逐题差异或重复执行不一致都会导致命令失败。仅在离线环境中验证检索函数，未覆盖 HTTP、并发、外部 LLM 或完整 Agent 回答。
