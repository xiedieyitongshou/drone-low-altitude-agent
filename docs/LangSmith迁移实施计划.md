# 低空 Agent 的 LangSmith 迁移实施计划

**建议先投入 1～2 人日，验证一次跨版本评测对比。** 结果值得长期使用，再接入开发环境的 Trace。两项独立开关，任何阶段都能停在本地模式。

截至 2026-12-17，A 阶段已完成两份脱敏实验的真实上传及云端 API 回读验收，详见 A5。B～D 仍为计划。原基线来自 2026-12-15 的 `34ea5c3`，A 阶段基于 `1d5f2c3` 工作区，均包含未提交修改。范围不含历史回填、自托管和前端重写。文中的工时、采样率及性能阈值均为建议值。

## 1. 哪些维护工作可以交出去

| 工作 | 本地继续负责 | 交给 LangSmith | 接入后停止做的事 |
|---|---|---|---|
| 对用户展示执行过程 | 权限、任务和会话关联、业务事件持久化、原有时间线 | 无需访问用户页面 | 不给前端加云端依赖或第二套权限 |
| 开发排障 | 记录一次业务事实，提供阶段边界、结果码和关联 ID | 调用树、跨请求筛选、会话聚合、耗时和异常分析 | 停止开发内部通用 Trace 检索、瀑布图和统计后台 |
| 模型运行情况 | 从模型响应提取模型名、供应商和真实用量 | Token 与成本趋势、阈值告警 | 不自建计费看板，未匹配单价的模型只报用量 |
| 评测执行与判分 | Git 中的样例和期望、模拟依赖、会话推进、Python 评分、pytest 门禁 | 接收实验，每条展示得分和版本差异 | 不在云端复刻评分公式、阈值或另养一份可编辑标准答案 |
| 报告与问题回流 | 保留 JSON 和精简离线摘要，审核脱敏后的新回归样例 | 实验历史、差异筛选、失败案例查看 | 停止人工拼接跨版本对比表和扩充四套 Markdown 详细模板 |

现有 [Trace 查询](../app/services/agent_trace.py) 通过用户身份关联请求与会话，[任务服务](../app/services/mission_task_management.py) 直接查 Trace 表，[前端时间线](../frontend/src/components/TraceTimeline.tsx) 依赖现有 API。保留数据库、接口和本地计时口径。首期不会减少这部分代码，节省来自减少手工排障、报告工作和未来要开发的页面。

平台可以接管[实验对比](https://docs.langchain.com/langsmith/compare-experiment-results)、[监控看板](https://docs.langchain.com/langsmith/dashboards)和[告警](https://docs.langchain.com/langsmith/alerts)。账户方案、存储期限、数据区域与用量预算在首次联网前核实。采样后的统计只代表已上报请求。

## 2. 先用已有失败样本验收

本地重新运行现有脚本得到以下基线。样例数与通过数属于本地评测，不能用来推断真实用户请求成功率。

| 评测 | 本地结果 | 实验中的一行 | 注意事项 |
|---|---|---|---|
| [RAG](../scripts/rag_eval.py) | TF-IDF 7/9，BM25 10/10，Mock Embedding 8/10，Hybrid 11/11 | 一个检索器实验内的一个 case | 各检索器适用样例不同，只对同一批样例做逐行对比 |
| [工具调用](../scripts/tool_calling_eval.py) | 9/9，含 1 个追问续答 | 一个 case，保留续答检查 | 默认使用隔离工具，区分 `runtime_fixture` 和真实工具 |
| [多轮状态](../scripts/multi_turn_state_eval.py) | 7 组，15/15 轮 | `case_id + turn_index` | 按原会话顺序运行，继承准确率按字段计数 |
| [失败恢复](../scripts/failure_recovery_eval.py) | 7/7 | 一个注入故障的 case | 工具按预期失败且正确恢复，可以判分通过 |
| [语义解析](../scripts/semantic_parser_eval.py) | 已校验 153 个单轮和 12 组三轮，共 189 轮，未重跑模型 | 单轮 ID 或会话样例 ID 加轮次 | 仅覆盖解析与首次规划，保持冻结样例、评分指纹和滚动状态 |

**首批选 TF-IDF 与 Hybrid。** 两者共有 9 条适用样例，按相同标准为 7/9 与 9/9。两条差异是 `rag_wind_survey_001` 和 `rag_warning_topic_001`。其余两条只适用于本次对比中的 Hybrid，保留在完整报告里。选择这个试点可以验证真实差异，无需调用付费模型。

### 立即可运行的本地复现

在仓库根目录的新 PowerShell 会话中运行。输出到临时目录，避免改写已保存的报告。以下命令已在当前工作区验证。

```powershell
$python = ".\.venv\Scripts\python.exe"
$env:LLM_ENABLED = "false"
$env:NL_PARSER_MODE = "rule"
$env:LANGSMITH_TRACING = "false"
$out = Join-Path ([System.IO.Path]::GetTempPath()) ("drone-rag-" + [guid]::NewGuid().ToString("N"))
& $python -B scripts/rag_eval.py --retrievers tfidf,hybrid --report-dir $out
if ($LASTEXITCODE -ne 0) { throw "RAG Eval failed" }
$report = Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $out "rag_eval.json") | ConvertFrom-Json
$report.results | Group-Object case_id | Where-Object Count -eq 2 | ForEach-Object {
    $pair = $_.Group
    if (($pair | Where-Object retriever -eq "tfidf").passed -ne ($pair | Where-Object retriever -eq "hybrid").passed) {
        $pair | Select-Object case_id,retriever,passed
    }
}
```

## 3. 按独立变更交付

| 顺序 | 预计投入 | 交付物 | 继续条件 |
|---|---:|---|---|
| A. RAG 实验试点 | 1～2 人日 | 单向导入程序、干运行、两次实验对比 | 能在同一数据集中找齐两条差异，核对成本低于本地操作 |
| B. 开发环境 Trace | 2～3 人日 | 统一 SDK 适配、脱敏测试、五类排障场景 | 能解释错误来源，关闭或断网时业务行为保持一致 |
| C. 扩展评测与精简报告 | 2～3 人日 | 其余四类结果映射、按需上传、精简 Markdown | 本地与平台逐条评分一致，原有门禁和离线产物可用 |
| D. 可选线上试运行 | 1～2 人日，另观察 1～2 周 | 小流量采样、费用与延迟记录、回滚演练 | 已确定数据出口和预算，排障节省超过维护开销 |

A、B 可分别启用。偶尔本地演示或很少比较版本时，可以只做 A，甚至保留现状。A 到 C 合计 5～8 人日，全部约 6～10 人日。试点优先验证节省的时间，避免为每个已有脚本都添加平台功能。

### A. 导入现有结果，只执行一次评测

1. [rag_eval.py](../scripts/rag_eval.py) 记录评测及每条检索的 UTC 起止时间。检索耗时继续用 `perf_counter` 计算，原 JSON 字段和 Markdown 保留。旧报告缺少绝对时间，留在本地。
2. [upload_langsmith_eval.py](../scripts/upload_langsmith_eval.py) 用已有依赖读报告、核对样例并构造两份请求。默认离线，只有显式 `--upload` 才读密钥并发送。脚本不执行 Agent、检索或模型。
3. 按[外部实验导入接口](https://docs.langchain.com/langsmith/upload-existing-experiments.md)向所选区域的 `POST /api/v1/datasets/upload-experiment` 提交，每个检索器一份。两个实验共享专用的外部数据集。**不要在网页手动创建同名数据集**，该接口只复用由它创建的外部数据集。Git 仍是唯一样例来源。
4. 实验名含检索器、Git 短 SHA 和批次号。脚本从评测时生成的报告读取版本，不依赖上传时的工作区。缺少 Git 的离线环境会标记 `unknown`。评测器摘要为执行时 `rag_eval.py` 的 SHA-256。

| 导入字段 | 构造办法 |
|---|---|
| `dataset_name` | 由套件、比较子集、样例和期望值摘要确定，例如 `drone-rag-common-v1-<hash>`。同一比较组不含模型名或代码版本 |
| `row_id` | 固定命名空间的 UUIDv5，输入为数据集标识与稳定样例键。检索器放在实验元数据中，两边行 ID 相同 |
| `inputs / expected_outputs / actual_outputs` | 首批仅用合成 case ID、类别、期望行为枚举、实际检索状态及数量。排除原文、知识正文和访问上下文 |
| `evaluation_scores` | 直接映射 `passed`、`checks.hit_value`、`recall_value`、`fallback_behavior_pass` 等已存在的分数。布尔值转 0/1，不适用的空值跳过 |
| `summary_experiment_scores` | 对 9 条交集复用原 `summarize_results`，不套用完整 11 条的汇总。完整报告与 CI 门禁仍按各自原分母计算 |
| 时间与版本 | 每行 `start_time/end_time` 在 `experiment_start_time/experiment_end_time` 内。记录执行时的 Git SHA、工作区修改标记、套件摘要、检索器、评分版本，不能用上传时的版本代替 |

#### A1. 一次评测，反复离线核对

2026-12-17 本地试点的报告位于 `data/eval-reports/langsmith-a-20261217/rag_eval.json`，目录已被 Git 忽略。一次生成 20 行，TF-IDF 为 7/9，Hybrid 为 11/11。按共同样例分别得到 7/9、9/9，两条差异与第二节一致。若已有报告，直接运行以下命令。换一台机器时先按第二节生成新报告，把 `$report` 设为新路径。

```powershell
$python = ".\.venv\Scripts\python.exe"
$report = "data/eval-reports/langsmith-a-20261217/rag_eval.json"
& $python scripts/upload_langsmith_eval.py --report $report --compare tfidf,hybrid --dry-run
& $python scripts/upload_langsmith_eval.py --report $report --preview
```

省略模式时默认 `--dry-run`，输出样例数、差异 ID 和字段名。加 `--preview` 输出完整的两份脱敏请求体，不含认证头。两种模式均不读密钥。新生成的报告必须使用仓库的 `evals/rag/cases.json`，脚本会核对样例集摘要。

#### A2. 配置 LangSmith Cloud 开发工作区

1. 在 [Settings → API Keys](https://smith.langchain.com/settings) 创建有数据集和实验写入权限的个人访问令牌或开发工作区 Service Key。仅写 Trace 的 Tracing Key 不适用。无需启用 Trace、配置模型或安装 LangSmith SDK。
2. 在项目根目录已忽略的 `.env` 中参照 [.env.example](../.env.example) 填写 `LANGSMITH_API_KEY`，或使用进程环境变量，进程值优先。若密钥覆盖多个工作区，在 Settings → General 复制开发工作区的 UUID 到 `LANGSMITH_WORKSPACE_ID`。此值放入 `X-Tenant-Id` 请求头。不要把真实密钥写进示例文件、命令行参数或测试。
3. 核对[官方区域与密钥说明](https://docs.langchain.com/langsmith/create-account-api-key.md)。`LANGSMITH_ENDPOINT` 默认为 GCP US 的 `https://api.smith.langchain.com`。其他区域使用 `https://eu.api.smith.langchain.com`、`https://apac.api.smith.langchain.com`、`https://aws.api.smith.langchain.com` 或 `https://azure.api.smith.langchain.com`。不要附加 `/api/v1`。脚本只接受上述云端地址，不跟随重定向。

#### A3. 发布同一份报告并核对

确认预览、工作区和数据出口后，沿用 A1 的变量执行一次。

```powershell
& $python scripts/upload_langsmith_eval.py --report $report --compare tfidf,hybrid --upload
```

在 [Datasets & Experiments](https://docs.langchain.com/langsmith/compare-experiment-results) 打开脚本输出的 `drone-rag-common-v1-…` 数据集，选择两个实验点 Compare，以 TF-IDF 为基准，只筛选 `passed` 的变化。预期是两条改善、零条退化。其他分数如 MRR 可能在通过状态相同的样例上变化。这里展示结果和得分，完整检索详情留在本地。

回执保存在 `data/eval-reports/langsmith-receipts/`。在同一台机器、相同区域和工作区配置下，重复上传相同批次会跳过已确认项。若同一批次第二份被明确拒绝，修复权限后再执行同一命令。网络超时、服务端失败或响应缺少 ID 时会保留 `pending` 并阻止重发。用回执中的实验名核对平台，确认不存在后才移走对应待定回执并重试。若平台已创建，保留该回执并记录平台 ID，避免重复提交。跨机器或更改工作区配置后，先在平台核对批次。本地回执无法跨机器保证去重。

验收要求为每份 9 行、行 ID 一一对应、两条差异匹配。缺行、重复键、缺失时间、出站字段超出白名单或空交集必须在发出请求前报错。根据 [RAG 样例](../evals/rag/cases.json) 的 `retrievers` 先算出应运行的样例集合，再核对实际行，避免漏跑被交集掩盖。平台不可用时只重试发布，不重跑评测。

#### A4. 本地验收记录

2026-12-17 联合运行以下测试，158 项通过，出现 1 条 Starlette 测试客户端弃用警告。上传测试通过 `httpx.MockTransport` 验证请求体、认证头、区域选择、拒绝后续传、未知结果阻止重复提交。启动新 PowerShell 时，沿用第五节的离线环境变量。

```powershell
& $python -B -m pytest -q -p no:cacheprovider --tb=short tests/test_langsmith_eval_upload.py tests/test_rag_eval.py tests/test_eval_regression.py tests/test_eval_cli.py tests/test_rag_fallback.py tests/test_rag_business_metadata.py tests/test_rag_risk_and_empty.py tests/test_rag_context_mapper.py tests/test_rag_policy.py tests/test_knowledge_retrievers.py tests/test_tool_calling_eval.py tests/test_failure_recovery_eval.py tests/test_multi_turn_state_eval.py
```

本机试点目录中保留了 `langsmith-dry-run.json` 和 `langsmith-preview.json` 两份离线核验文件。前者是差异摘要，后者是脱敏请求体。发布时只读取原始 `rag_eval.json`，无需手动编辑这些文件。

#### A5. 开发工作区真实联调记录

2026-12-17 复用 A1 的报告，上传前确认目标数据集不存在。两次提交共用一个外部数据集。云端回读确认 9 个样例、2 个实验、18 条运行记录。逐条核对样例 ID、输入、期望、实际输出、起止时间、检索耗时，以及 120 个逐项分数和 14 个汇总分数，均与本地预览一致。实验详情中的运行数首次查询时为 0，复查时两份均为 9，没有重新提交。

| 共同样例上的指标 | TF-IDF | Hybrid |
|---|---:|---:|
| 通过数 | 7/9 | 9/9 |
| Recall@K、Hit@K | 0.60 | 1.00 |
| MRR | 0.60 | 0.90 |
| 权限泄漏率 | 0 | 0 |

按 `passed` 对比，`rag_warning_topic_001` 和 `rag_wind_survey_001` 由兜底变为成功命中，其余 7 条保持通过。另有 `rag_policy_shenzhen_001` 的首个相关结果从第 1 位降至第 2 位，`mrr_value` 从 1 降至 0.5。只看通过率会漏掉这条排名变化。

数据集和实验 ID、对比链接、逐行分数保存在本机 `data/eval-reports/langsmith-a-20261217/langsmith-verification.json`，由 Git 忽略。此次核对使用 API，尚未计量网页排查的人工耗时。

**试点决策。** 用同一份本地结果分别计时，任务为找出差异 ID、判断改善方向、定位失败检查项。平台耗时包含发布和处理异常所用的人工时间。若本地脚本更快且不需要保留实验对比，就停用上传。Trace 是否继续，单独用最近一次多轮或工具超时排障所花的时间判断。

### B. 从已有观测点接入开发 Trace

采用 [LangSmith 自定义埋点](https://docs.langchain.com/langsmith/annotate-code)，无需改写 Agent 框架。拟加一个 `app/services/langsmith_observer.py` 隔离可选 SDK。业务函数继续调用现有观测函数。关闭时使用空操作，SDK 不可用时报告一次配置故障并继续本地运行。

| 现有入口 | 改造方式 | 避免重复或误报 |
|---|---|---|
| [observe_run](../app/services/run_observability.py) 和 [task_orchestrator](../app/services/task_orchestrator.py) | 外层请求建一个根 Run。获取预算实际分配的 ID 后，把本地 UUID 写入 `local_trace_id`。在请求出口记录最终结果、降级原因与本地落库状态 | 内层 `reuse_existing=True` 不再建根。超时可能替换未持久化终态，不在每次 `finish` 或 `flush` 上传 |
| `measure_stage` 与 [工具执行器](../app/agent/executor.py) | 选取 parser、context_merge、planner、tool、knowledge、composition。工具执行阶段附加注册名、成功状态和错误码 | 保留本地耗时。被权限拦截的调用标明拒绝，不能统计成已执行工具。业务失败即使没有抛异常也要记录 |
| `trace_dependency` 与 [语义模型](../app/services/semantic_task_parser.py)、[通用模型](../app/services/llm_client.py) | 每次实际模型请求建一个 LLM Run，每次天气请求按尝试号记录。补齐 `ls_provider`、`ls_model_name` 和可取得的 `usage_metadata` | 跳过重复的 llm 和 weather_http 计时层。缺失用量留空，先核对供应商单价再使用[成本统计](https://docs.langchain.com/langsmith/log-llm-trace) |
| 上下文合并、计划、分支、降级 | 复用已有事件提取字段来源、改动字段名、失效工具、错误码和结果枚举 | 不把每条事件转成独立 Run，不上传整个 Session 或任意 metadata。不从平铺事件逆推调用树 |

**并发与隐私。** 使用已有 [请求线程池](../app/services/execution_budget.py) 和[多地点并发](../app/services/comparison/location_comparison.py) 的上下文传播路径。各分支用随机分支 ID，禁止把地点写进节点名。在线程池和超时场景核对父子关系及迟到结果。用环境独立密钥对用户、会话和适用的租户标识做 HMAC，得到稳定的 [thread_id](https://docs.langchain.com/langsmith/threads)，传递到子 Run。无会话时省略，不能把所有空会话分为同一组。

**发送边界。** 仅传允许的结构化字段。保留 `success / clarification / degraded / failed` 的业务含义。对未知值只报通用类别。禁传用户原话、完整 Prompt、坐标、任务内容、标识原值、文档片段、请求头、异常文本和堆栈。对 SDK 自动捕获的参数、返回值和异常也要检查实际请求体。现有 [summarize_payload](../app/agent/trace.py) 的截断无法清除所有敏感内容，可再用 [SDK 脱敏](https://docs.langchain.com/langsmith/mask-inputs-outputs)。独立的 REST 实验导入必须自行过滤。

**验收用例。** 固定响应、关闭真实模型，开发环境用 100% 采样核对下面五类请求。普通测试使用假客户端，只在授权的开发工作区做端到端抽查。

- [ ] 成功与追问。每次请求一个根，两轮同一线程、不同本地 Trace ID，追问不出现已执行工具。
- [ ] 修改地点。可见 `modified_fields=["location"]`、时间字段来源与失效工具。不同用户同名会话不串联。
- [ ] 多地点并行。各分支、工具和天气请求归属正确。单次模型请求只计一次用量。
- [ ] 超时、重试与拒绝。次数与本地事件一致，超时后迟到的分支不得把失败改成成功。已降级的请求能按结果筛出。
- [ ] 注入断网、401、429、SDK 异常和敏感哨兵字符串。业务状态、错误码、原异常、任务写入次数、前端读取权限均与关闭时相同，出站请求不含哨兵。不得因观测失败重复执行工具。禁止在事务、收集锁或请求退出时同步等待云端发送。

### C. 扩展评测并撤掉重复工作

- [ ] 复用 A 的发布程序，按工具调用、失败恢复、多轮、语义解析依次扩展。共用时间字段与白名单转换，保留现有评分和汇总函数。标准评测的 `passed` 不通过二次组合所有 checks 生成。多轮按字段计算的准确率不能用轮次通过率代替。
- [ ] 语义解析在一次完整执行结束后读取 JSONL、metadata 与 summary。运行期间脚本拦截 `httpx.Client.post`，发布必须在外部进程进行。仅导出 `passed`、`wrong_ready`、耗时和枚举，过滤 `calls`、`context`、`raw_payload`、错误原文。试跑子集与 189 轮全集分开。线上问题经脱敏、复现和审核后加入独立增量集，冻结的 189 轮保持原样。
- [ ] 在 [CI](../.github/workflows/ci.yml) 的手动完整评测之后增加可选发布任务，只读本次构建的独立产物目录。原评测失败也要保留产物。发布失败单独标记，不覆盖原退出码。默认 PR 和快速门禁不读平台密钥，不联网、不增加模型调用。
- [ ] 连续两次对照通过后，将四个 `build_markdown_report` 的通用部分收敛为离线摘要，保留总分、关键失败 ID、JSON 路径和可选实验链接。先查报告消费者，保留既有文件名与历史报告。[CLI 测试](../tests/test_eval_cli.py) 要求评测失败时也产生 JSON 和 Markdown。
- [ ] 在平台对比两次结果，确认仅显示真实的回归与改善。外部导入只提供实验行，不会还原历史子调用树。需要深挖时按 case ID 在开发环境用相同配置和隔离工具复现，区分本次复现与原始运行。

### D. 有实际流量再评估线上采样

1. 开发和生产使用独立的 `LANGSMITH_PROJECT`，服务端密钥从环境或 CI Secret 注入。确认云区域、访问成员、保留期及月度上限后再开放线上出口。开发验收前不上传真实用户数据。
2. 开发环境先对照开关各跑 3 轮、每轮 100 次固定请求，比较端到端 p95、错误数和任务写入次数。建议 p95 增幅不超过 5%，不新增业务错误或重复写入。指标取自客户端，避免漏掉请求返回前的观测开销。
3. 首次线上试运行建议按 [SDK 采样](https://docs.langchain.com/langsmith/sample-traces) 设置 `LANGSMITH_TRACING_SAMPLING_RATE=0.05`。随机采样可能遗漏错误或某些会话轮次，本地仍完整记录。按实际日请求量 × 采样率估算日上报 Trace 数，另算评测、留存和可选评审模型的费用。首期不开在线 LLM 裁判。
4. 观察 1～2 周，记录每周实际比较次数、每次排查用时、上传失败处理时间和平台费用。若没有实际使用、出现敏感信息、超出预算或业务性能超标，暂停对应模块。

## 4. 回滚和维护成本验收

| 触发条件 | 操作 | 验证 |
|---|---|---|
| 评测发布异常或分数不一致 | 关闭可选发布任务，保留本地报告和本批次回执 | 本地 pytest 退出码和 CI 产物不受影响。修复转换后按批次核对再发 |
| Trace 异常或响应变慢 | 设 `LANGSMITH_TRACING=false` 并滚动重启服务，若仍有异常则回退适配器版本 | 无新增平台流量，原 Trace API、时间线、拒绝和超时路径可用 |
| 意外上传敏感内容 | 同时停用两条出口，核对已上传范围，按工作区流程清理，若凭据泄露则轮换 | 检查已发送数据与清理结果，重新通过脱敏测试后再开放 |

Trace 的 SDK 开关不能阻断独立的 REST 发布。关闭上传也不会自动删除已经发送的数据。计划不改数据库结构，无需数据回迁。

**每月复盘公式**

> 每月净节省工时 = 对比次数 × 每次节省时间 + 排障次数 × 每次节省时间 − 适配、升级、排查上传故障的时间。

平台费用单列，初始开发人日另算。可用初期总投入工时除以每月净节省工时，估算回本月数。连续两个迭代没有节省，停止扩展，保留有收益的部分。新增一个工具只需使用已有执行器，新增普通样例只改 Git 数据集，新增评分只改本地评分和允许导出的字段。若需要维护第二份规则，先调整集成方式。

## 5. 本地验收记录与复跑

2026-12-15 首次运行继承了本机 `semantic_v1` 配置，旧模型路径的 13 个测试失败。显式指定旧路径后，语义集成测试仍由自身 fixture 切换到 `semantic_v1`。两组一起运行共 84 项通过，7 条 Starlette 弃用与 Pydantic 序列化警告。另已通过语义样例及评分指纹校验。没有执行 LangSmith 云端验收或真实模型回归。

```powershell
$python = ".\.venv\Scripts\python.exe"
$env:AGENT_RUNTIME_MODE = "loop"
$env:LLM_ENABLED = "false"
$env:NL_PARSER_MODE = "rule"
$env:NL_PARSER_STRATEGY = "legacy"
$env:SESSION_MEMORY_BACKEND = "ttlcache"
$env:DATABASE_URL = "sqlite:///:memory:"
$env:LANGSMITH_TRACING = "false"
$env:PYTHONIOENCODING = "utf-8"
& $python -B scripts/semantic_parser_eval.py --validate-only
if ($LASTEXITCODE -ne 0) { throw "Fixture validation failed" }
& $python -B -m pytest -q -p no:cacheprovider tests/test_eval_regression.py tests/test_eval_cli.py tests/test_run_observability.py tests/test_agent_trace_api.py tests/test_agent_observability_e2e.py tests/test_trace_recording.py tests/test_semantic_task_parser_integration.py tests/test_semantic_parser_eval.py
```

实施时新增发布转换、脱敏、采样开关、并发与断网测试。每次变更先复跑上述基线和新增测试，再执行现有完整 CI。线上试运行须单独记录平台实测结果。
