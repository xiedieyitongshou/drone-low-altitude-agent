# 混合检索与 LLM 证据校验

Docker Compose 的 `app` 默认启用单轮混合检索、统一重排和证据校验。Agent 知识工具和检索接口共用[正式入口](../app/services/advice_retriever.py)。原问题和入选正文会发送给配置的模型服务。模型缺失、密钥无效或引文校验失败时，服务返回错误，不会放行未经校验的正文。

## 部署与回退

复制 `.env.docker.example` 到 `.env`，已有配置保留并核对以下项目。

| 配置 | Docker API 默认值 | 用途 |
|---|---|---|
| `RAG_EF1B_ENABLED` | `true` | 混合检索，优先于旧的 `RAG_E1_PLUS_ENABLED` |
| `RAG_QUESTION_RECALL_ENABLED` | `false` | 仅在回退模式控制问法向量召回，单轮模式总是启用问法召回 |
| `RAG_SINGLE_PASS_ENABLED` | `true` | 单轮混合召回并统一重排，包含关联问法向量召回 |
| `RAG_LLM_EVIDENCE_ENABLED` | `true` | 对最终非空问答候选进行证据校验 |
| `LLM_ENABLED` | `true` | 共享模型客户端，需填写 `DEEPSEEK_API_KEY`，其他已启用的模型功能也会使用它 |
| `RAG_BGE_HOST_DIR` | `./.local/private/models` | 宿主机模型根目录，只读挂载到 `/models` |
| `RAG_BUILD_TARGET` | `rag-bge` | API 构建阶段，包含 CPU 版 PyTorch 和 ONNX Runtime |

模型目录需包含 BGE-small-zh-v1.5 的 `embedding/model.safetensors`、BGE-reranker-base 的 `reranker/onnx/model_quantized.onnx` 和各自的分词器与配置。可核对[模型摘要](evidence/rag-optimization/rag-e1plus-20261220/original-runtime.json)。镜像不下载权重。首次构建需要访问 PyTorch CPU 软件源和 PyPI。已在其他目录存放模型时，将 `RAG_BGE_HOST_DIR` 设为其绝对路径。

运行 `docker compose up -d --build app`。首次检索加载模型可能需要十几秒。在 `POST /knowledge/advice/retrieve` 的 `retrieval_metadata` 中查看 `pipeline=single_pass` 和 `llm_evidence_status`。没有候选时跳过模型。健康检查只验证服务存活，模型文件缺失会在检索时报 `bge_unavailable`。

- 只关闭证据校验时，显式设置 `RAG_LLM_EVIDENCE_ENABLED=false`。如果禁止所有模型服务调用，还需设置 `LLM_ENABLED=false`。
- 恢复轻量 BM25 时，再设置 `RAG_EF1B_ENABLED=false`、`RAG_E1_PLUS_ENABLED=false`、`KNOWLEDGE_RETRIEVER=bm25` 和 `RAG_BUILD_TARGET=standard`。
- 修改配置后重新执行上述构建启动命令。仅重启现有容器不会更新环境变量。
- 直接运行 Python、单独执行 `docker build` 以及 Compose 的测试和离线评测保留轻量默认值。旧的 `docker-compose.rag-e1-plus.yml` 仅用于兼容本地镜像名称。

## 单轮混合检索与统一重排

保留 `RAG_EF1B_ENABLED=true` 和 `RAG_LLM_EVIDENCE_ENABLED=true`。设置 `RAG_SINGLE_PASS_ENABLED=true` 后用 `docker compose up -d --build app` 更新服务。有效原问对应的响应带有 `retrieval_metadata.pipeline=single_pass`。无原问的业务建议走原流程。

**回退至旧版**时设置 `RAG_SINGLE_PASS_ENABLED=false`，保留 `RAG_QUESTION_RECALL_ENABLED=false`，运行 `docker compose up -d --no-deps --force-recreate app`。有原问时确认 `pipeline=ef1b`。恢复单轮版时将前者改回 true 再重新创建容器。两种模式共用发布库，无需重建知识索引。

1. 压缩空白，保留原问语义。只给 BM25 补充请求中已有的风险原因、预警类型和级别，不推测额外条件。向量通道用原问匹配切片和绑定的关联问法。
2. 两路沿用权限、有效期、地区等适用性检查。按切片融合后最多取 `max(10, 3 × top_k)` 个候选。
3. BGE 对原问与每条候选正文成对打分，按分数降序排列，同分沿用融合顺序。原融合分保存在 `metadata.hybrid_score`。此路径的 `RAG_CONFIDENCE_THRESHOLD` 作用于重排分数，默认 0.2。
4. 取通过阈值的前 K 条正文交给证据校验。关闭模型校验将直接返回本地结果。单轮路径不使用别名替换、词面覆盖率、二次改写检索或指标词典过滤。

[200 题对照与复算](evidence/rag-optimization/single-pass/README.md)

## 旧版可选的问法向量召回

仅在回退模式下，设置 `RAG_QUESTION_RECALL_ENABLED=true` 并重新创建 API 容器即可启用。首次部署新代码需重新构建镜像。设为 `false` 可单独回退，原有问法辅助重排和 LLM 开关不受影响。仅增强版有原问的检索启用此功能，响应的 `retrieval_metadata.question_recall=true` 表示已进入该路径。

向量通道在截取候选前，对通过权限和适用性检查的每个切片，取原有切片向量与绑定问法向量中的最高余弦相似度。相同问法不重复计分。业务加分仍只应用一次。改写重试使用该轮查询向量。BM25 与向量通道按 `chunk_id` 融合，同一文档的不同切片可以分别入选。

问法仅辅助检索和重排。开启时返回的 `snippet.content` 只包含切片正文，标题、来源和标识保留为独立字段。DeepSeek 仍只看原问与正文，问法不能作为引文。参见[200 题开关对照](evidence/rag-optimization/question-recall/README.md)。

## 知识维护

- 按请求锁定已发布的知识版本，从快照源文件生成内存分片、BM25 索引和 BGE 向量。SOP 只有在正好切为正文和备注两段时合并，多步骤仍保留原分片。发布新版本自动使用新视图。磁盘索引和其他链路保持原样。
- [关联问法](../app/services/rag_ef1b_questions.json) 按分片 ID 及标题、正文、备注指纹绑定。指纹使用 Python 的 json.dumps([item.title, item.advice_text, item.notes], ensure_ascii=False) 默认分隔符，取 UTF-8 的 SHA-256。新知识和指纹变化的知识仅按正文重排。更新问法前应检查正文能否回答，经审核后同时更新指纹并重启加载新文件。
- 仅旧版回退时，混合召回、两轮词面判断、访问控制、业务约束和最终数值校验沿用 E1+。两轮词面判断均未通过时，用首轮问题向量选出最相近的关联问法。正文与问法分别单条重排，各占一半，阈值为 0.50。没有问法只用正文。问法只辅助排序，不作为答案证据。
- 旧版数值规则不覆盖所有非数值问题。表单、菜单、公式、网址等具体要求可能得到主题相关但不充分的内容。

## 旧版隔离回归

在仓库根目录运行以下命令。脚本只使用本机已有镜像，断网执行，当前代码、正式知识、冻结样本和模型均只读挂载。容器的临时索引不向外发布。

```powershell
$models = (Resolve-Path '../public-opinion-analysis-refactor/backend/data/models').Path
./scripts/rag_ef1b_regression.ps1 -ModelDir $models -Image drone-agent-rag-bge:local
```

固定 100 条原库样本与 48 条数值扩展样本，后者增加 18 篇测试知识。校验 85 条问法、模型文件和原始快照。对照 [B 组逐题基准](../evals/rag/multi_query/ef1b_reference.json) 检查状态、原因、分片顺序、复核路径与命中重排分数，分差须小于 0.000001。任一不符退出失败。输出保存在 data/eval-reports/ef1b-时间戳。通过表示复现历史表现，其中包括已知错误。

[接入回归报告与逐题证据](evidence/rag-optimization/ef1b-20261226/README.md)
