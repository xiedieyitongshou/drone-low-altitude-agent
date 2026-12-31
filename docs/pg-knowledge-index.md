# PostgreSQL 知识索引与自动增量更新

## 单次重排的 D / A 切换

PostgreSQL Compose 覆盖文件默认启用 `RAG_RERANK_SPOKEN_ENABLED=true`（D）。文本查询用已有查询向量从每个切片的口语问法中选出最相近的一条，拼在正文前送入 BGE 重排。没有问法的切片仍用正文。问法不写入证据，结构化查询不受影响。未使用覆盖文件且未指定变量时，代码默认使用 A。

回退到 A 时，在 .env 设置 `RAG_RERANK_SPOKEN_ENABLED=false`，用下文的 Compose 配置执行 `docker compose up -d --no-deps --no-build --wait app`。恢复 D 时改回 true 并重复执行。切换无需重建数据库索引，A 仍保留召回阶段的口语向量。

复测使用独立数据库。在 PowerShell 设置 `$env:PG_INTEGRATED="1"`，执行 `./scripts/test_pg_agent_offline.ps1 -ModelDir <模型目录> -Replay documents`。需要本地实验数据及 `evals/rag/documents/ade/ade.jsonl`。测试临时启用实验切片配置，逐题核对两组送审前的切片和顺序，不调用 DeepSeek。

## 使用 PostgreSQL 检索部署

在项目根目录使用 `docker compose -f docker-compose.yml -f docker-compose.pg-rag.yml`，下文简写为 Compose。Windows 可在本地 .env 设置 `COMPOSE_FILE=docker-compose.yml;docker-compose.pg-rag.yml` 后直接使用 docker compose。单独使用基础文件仍指向旧卷和文件检索。

**已有数据库请先迁移。** 覆盖文件使用独立的 postgres_parade16 卷。先停写，保留原卷，逐库使用 pg_dump 和 pg_restore 做逻辑迁移，核对表数据后再切换。不要让两个 PostgreSQL 实例共用同一个数据目录。切换后若已有新写入，回退之前必须同步新增数据。

准备好本地 BGE 模型目录和数据库参数后，用上述组合配置执行以下步骤。

1. `build app frontend`，随后 `up -d --wait postgres redis`。确认目标库已安装 vector、pg_search。
2. `run --rm --no-deps --entrypoint python app -m alembic upgrade head`。
3. 空库或原 17 条种子库执行 `run --rm --no-deps --entrypoint python app -m scripts.pg_knowledge_index --install-s7`。自有知识库只需重建时使用 `--rebuild`，不会引入 S7。
4. `up -d --wait app frontend`。调用 /knowledge/advice/retrieve 确认 retrieval_metadata.retriever 为 pg_hybrid。后台每 2 秒检查变更。

### S7 版本与验证

PostgreSQL 覆盖文件启用法规分条 V2 和 D 重排。S7 安装从原 17 条、4 份基础法规、42 份筛选法规、156 条中文业务资料中按 ID 补缺。导入与全库重建共用事务，失败回滚，重复运行不覆盖已有 ID。仅在首次安装或明确需要补回缺失文档时运行。日常更新通过后台和 PostgreSQL 增量任务完成，启动时不会重新灌入已撤下的资料。更换分条策略后须用 `--rebuild` 重建存量。安装前备份数据库。已有自定义数据的库应先核对同名 ID 和权限。

S7 基线为 219 条、8,081 个切片、85 条口语问句。安装后用以下查询核对覆盖和版本。

```sql
SELECT count(DISTINCT document_id), count(*),
       (SELECT count(*) FROM rag_parade.rag_questions)
FROM rag_parade.rag_chunks;
SELECT count(*) FROM rag_parade.rag_chunks c
JOIN knowledge_documents d ON d.id=c.document_id
WHERE d.xmin<>c.source_xid OR d.updated_at<>c.revision;
```

冻结材料用于业务知识检索。部分手册为章节摘录，社区经验不能替代厂家操作要求。法规转录未逐条核实现行效力，请按来源、日期与适用地区复核。测试标签和参考答案不参与建库。

[规模 S1–S4](../evals/rag/scale150/README.md) · [业务资料 S5](../evals/rag/business250/README.md) · [中文 S6/S7](../evals/rag/cn250/README.md) · [适配后 250 题](../evals/rag/cn250/adapted/README.md) · [端到端与资源](../evals/rag/cn250/e2e/README.md)

### 双链路对照

运行 `pwsh -NoProfile -File scripts/test_pg_agent_offline.ps1 -ModelDir <本地模型目录> -Compare`。固定 100 题，两轮交替顺序。两组首位命中 55/67、前三命中 62/67、负例空返回 7/33。文件和数据库 P95 分别为 404.77 和 398.35 毫秒。仅衡量检索层，未评估最终生成回答。参见[逐题结果](evidence/rag-optimization/pg-single-pass.csv)。

### 本机 Docker 切换验收

2026-12-30，使用已有 single-pass 镜像的依赖环境和本次发布代码构建 pg-release。旧卷保留。两个业务库迁移前后分别核对 18 和 21 张表的行数和行内容摘要，均一致。17 个切片全部匹配源记录版本，重试队列为空，数据库统计显示自动检查持续执行。四个服务健康。

直接请求运行中 API 的 /knowledge/advice/retrieve，以下均走 pg_hybrid。

- “湿度高，测绘前应该怎么检查设备和镜头，避免结露？”命中 advice-humidity-equipment-002。
- 巡航、慎飞、雷暴风险的结构化查询命中 advice-thunderstorm-delay-001。
- “高湿环境下镜头结露怎么检查”两次返回 fallback，原因码 insufficient_llm_evidence。此处记录接口输出，不能据此确定是哪一步过滤了证据。

## 扩展兼容性记录

Docker 临时数据库验证通过 PostgreSQL 16.16 与 19.0，两者均使用 pg_search 0.28.4 和 vector 0.8.7。16 版镜像为 paradedb/paradedb@sha256:0cf32f28d852957549d95db28da7d8de9a5a73ccd52dedba5d8ad789cfc91f3e。原有 PostgreSQL 16.15 Alpine 容器未更换或安装扩展，仅持久化原生方案。扩展验证使用 17 条公开知识的独立副本，测试结束后临时容器已移除。

在这两个扩展环境中设置 RAG_PG_BACKEND=parade、RAG_PG_COMPARE=1 运行文末集成测试，两次均通过。无上下文时 Top-1 为 64/85、Top-5 为 65/85，带绑定上下文时分别为 84/85 和 85/85。和原生方案的命中总数相同。未比较性能，不能据此推断两者排序完全一致。常规回归 72 项通过，跳过的 2 个真实模型用例和 1 个数据库用例另行通过。

开关启用后，E-F1-B 单次检索模式接管文本问答（含会话追问）及结构化业务知识查询。结构化建议和切片来自同一次数据库查询，只有文本问答参与扩展问句匹配。Agent Loop 在推荐和比选完成后使用已返回的业务结果组装知识建议，不会重新发起搜索。默认沿用文件索引，管理后台发布、旧版多次检索和维护控制文件不变。

## Agent API 隔离验收

从项目根目录执行以下命令，模型目录下需要有 embedding 和 reranker。脚本使用已下载的 ParadeDB 16 镜像和 drone-agent-rag-bge:single-pass。临时容器只连接 Docker 内部网络，不加载宿主 .env，不连接业务库。

```powershell
pwsh -NoProfile -File scripts/test_pg_agent_offline.ps1 -ModelDir <本地BGE模型目录>
```

通过 FastAPI TestClient 注册登录，调用 /agent/query，使用规则解析、固定天气、真实 BGE 和独立 PostgreSQL 会话。导入项目的 17 条静态知识作为种子后重建，运行时禁止调用文件快照和文件建议库入口。未调用 DeepSeek、实时天气或云端 Trace。

| 场景 | 请求轮次 | 观察结果 |
|---|---:|---|
| 深圳报备政策 | 1 | 深圳空域核查提示排第一 |
| 本地报备政策，补充深圳 | 2 | 先追问，后回退。新旧重排首分均为 0.109566，低于 0.2，未回答 |
| 本地无人机作业报备政策有哪些注意事项，补充深圳 | 2 | 先追问，再命中深圳提示 |
| 固定低风、中风、大风巡检评估 | 3 | 三种规则结论分别为适飞、慎飞、禁飞。只有慎飞命中缩短窗口建议，未将慎飞建议用于禁飞 |
| 广州推荐窗口 | 1 | 返回推荐窗口及 advice-recommend-window-001 |
| 深圳广州比选 | 1 | 返回排序及 advice-compare-topk-002 |

这组用例验证路由、适用性和回退行为。十轮中两轮澄清未检索，八轮访问同一数据库版本，五轮命中知识，三轮回退。未覆盖真实外部服务和生产 HTTP 部署。原始规则解析测试中，带“适合做…吗”的日期问句曾把多余文字并入城市，验收中的评估请求使用简洁的“深圳 + 日期时间 + 无人机巡检”格式。此处未调整解析器或置信度阈值。

## 构建与回退

在包含当前源码、真实 BGE 权重和目标数据库配置的应用容器中运行。先核对数据库名，确保业务表位于 public。原生实验库是 drone_agent_local。

```sh
export RAG_PG_BACKEND=native
python -m scripts.pg_knowledge_index --rebuild
python -m scripts.check_pg_knowledge
```

仅在实验进程中设置 RAG_PG_INDEX_ENABLED=1、RAG_EF1B_ENABLED=true、RAG_SINGLE_PASS_ENABLED=true 和相同的 RAG_PG_BACKEND。移除 RAG_PG_INDEX_ENABLED 并重启该进程即可切回文件链路。数据库连接失败会返回检索错误，不自动回读旧文件。

| 后端 | 独立 schema | 检索方式 |
|---|---|---|
| native | rag_native | GIN、simple 分词配置与 ts_rank，归一化 BGE 向量保存为 real[]，SQL 精确点积 |
| parade | rag_parade | 目标方案，需要已安装 pg_search 和 vector 的独立环境，使用 BM25 及精确余弦检索 |

原生实验沿用既有中文字和二、三元组切分。混合评分的 bm25_score 字段在 native 模式代表 ts_rank 加权分，以 lexical_backend 区分。两种后端均未启用近似向量索引。查询对小型库逐条计算向量分数，权限、适用性和运行控制在应用层过滤，随后融合、重排。口语化问句只绑定首片，优先采用文档自带问句，缺失时使用已有指纹校验的种子问句。

## 更新语义

重建只读取已审核、启用且处于有效期的知识。用事务锁串行化重建，单事务替换切片和问句。每条切片保存源文档的 updated_at 与 xmin，查询时必须同时匹配。因此即使直接 SQL 修改正文或权限而没有修改时间，旧片也不会继续返回。任意源行更新（含后台修改标志位）、数据库逻辑还原或导入都可能导致条目暂时不可见。失败回滚保留原索引，但不会解除源文档版本检查。

## 第二阶段增量 Worker

目标为装有 pg_search 和 vector 的 PostgreSQL。先在新版本应用容器里执行以下命令。已有第一阶段表时同样需要执行，补建重试表和文档索引。命令幂等，不清空索引。

```sh
RAG_PG_BACKEND=parade python -m scripts.pg_knowledge_index --init
```

为运行 FastAPI 的服务配置 RAG_PG_BACKEND=parade 和 RAG_PG_AUTO_INDEX=1，重新启动应用进程。默认关闭。检索读路径由 RAG_PG_INDEX_ENABLED 独立控制，可以先构建后切换。移除自动更新开关并重启即可停止轮询，保留已有索引。未初始化时 Worker 记录异常，不能替代初始化步骤。

### 工作机制

- 空闲时每 2 秒对照源行和切片版本，已提交的差异就是待处理队列，无需额外触发器。后台事务回滚不产生工作，进程重启可继续补齐。查询会扫描文档状态，适合目前的小规模库。
- 每个事务处理一篇文档。任意源行更新都会重新计算该文档的全部切片和问句，其余文档不重新编码。原始问句指纹失配时不再沿用旧问句。文档自己提供的 spoken_questions 则按现有内容使用。模型或切片规则整体变更时仍建议全量重建。
- 全量和增量共用数据库事务级 advisory lock，多实例竞争时只有一个写入者。模型计算完成后锁定并复核原行 xmin，变化时丢弃计算结果。撤回、停用、过期立即在检索端排除，随后清理索引。物理删除通过外键级联清理。
- 保存点内原子替换切片与问句。失败记录在 rag_parade.rag_retries，保存文档 ID、源版本、错误类型、次数和下次执行时间。等待从 2 秒递增至最多 300 秒，源版本改变可跳过旧退避。修复后自动移除失败记录。
- 多版本混合时，响应显示 pg-set- 前缀的版本集合摘要；每条建议和片段继续携带实际文档版本，权限检查使用文档版本。
- 文件索引的脏标记继续保留，便于切回旧链路后重建。自动模式下后台根据数据库当前版本计算同步状态。

## 第三阶段 管理后台接入

按上文初始化数据库并开启 E-F1-B、单次检索、PostgreSQL 索引和自动更新后，原知识管理页自动切换。默认配置仍走文件发布。

- 审核通过或编辑后，后台执行器增量发布。页面可见时每 4 秒刷新状态，保留表单未保存内容。未审核、撤回、未生效和过期的知识不计入待同步。
- 写入失败时旧正文不再命中。后台显示失败次数，管理员可用“立即重试”提前调度当前版本，实际发布仍由执行器完成。版本已变化或没有待重试任务时接口返回 409。
- 全局暂停继续使用原维护控制文件。重新启用的知识须匹配当前数据库版本和访问权限。手动全量重建记录 pg_full 任务，失败时回滚，成功也不会自动解除暂停或生成文件快照。

在隔离 Docker 环境运行管理接口、真实 BGE 和 PostgreSQL 检索联测。

```powershell
pwsh -NoProfile -File scripts/test_pg_agent_offline.ps1 -ModelDir <本地模型目录> -Admin
```

前端交互另用模拟接口验证，在 frontend 目录执行 `npm run test:e2e -- knowledge-publication.spec.ts --workers=1`。

### 隔离测试记录

```powershell
pwsh -NoProfile -File scripts/test_pg_agent_offline.ps1 -ModelDir <本地BGE模型目录> -Incremental
```

2026-12-30，PostgreSQL 16.16、pg_search 0.28.4、vector 0.8.7、本地 BGE。全量基线和空索引两次启动均通过。空索引逐条生成 17 片、85 问。新增审核通过至索引可见约 0.16–0.18 秒，单篇更新约 1.86–2.04 秒，仅两次观察，包含轮询等待，不是延迟承诺。额外测试文档经历一片到两片再回一片、问句替换、源事务回滚、并发修改、双执行器争锁、写入后故障回滚及重启重试、软删除、定时生效和过期、物理删除。原始 17 片的行 ID、版本号和 xmin 保持一致。开启 Worker 后离线 API 10 轮回归通过，未重跑外部模型及实时天气。

## Docker 原生验证

在隔离 PostgreSQL 16 中使用公开审核条目的副本测试真实 BGE、权限变化、修改失效、重新发布及回滚。集成测试需要显式指定 RAG_PG_TEST_URL 指向名为 rag_index_test 的空临时数据库，源连接只读取公开文档。执行 python -m pytest tests/test_pg_knowledge.py。

实际库构建版本为 pg-3ba20a011458440595b1560f0d718eb9。17 条原文、17 个切片、85 个问句、102 个 512 维向量。逐片正文和问句集合与原静态发布一致。生成时只提取 metadata_json.notes 作为备注，避免使用整段 JSON 造成额外切片和种子问句失配。

| 85 条已入库问句回查 | 文件 Top-1 | 原生 Top-1 | 文件 Top-5 | 原生 Top-5 |
|---|---:|---:|---:|---:|
| 不提供业务上下文 | 64 | 64 | 65 | 65 |
| 从目标知识补齐适用条件 | 85 | 84 | 85 | 85 |

无上下文时，深圳、广州、选窗、比选共 20 条被业务规则排除。提供条件后，“排期动不了，悬着拍和普通作业该挑哪个？”在原生方案中将悬停敏感性排在任务类型切换之前。此处比较的是绑定问句在候选融合阶段的位置，含目标信息，不能视作独立准确率或端到端效果。真实单轮“高湿环境下镜头结露怎么检查”命中 advice-humidity-equipment-002。
