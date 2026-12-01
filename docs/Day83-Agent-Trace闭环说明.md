# Day83：Agent Trace 查询闭环说明

## 目标

Day83 的目标不是继续增加新的业务能力，而是把第十三周已经完成的 trace、日志、错误兜底能力串成一个可查询、可解释、可溯源的闭环。

核心结果：

- Agent 每次运行都会生成 `trace_id` 和 `run_id`
- 工具调用、状态变化、异常、兜底、最终输出都会写入 `agent_trace_events`
- 用户可以通过接口查询自己本次 Agent 运行的完整 trace
- trace 查询严格按当前登录用户过滤，避免用户之间互相查看执行过程

## Trace 数据链路

当前 trace 链路如下：

1. `/agent/query` 在读取上下文和解析前生成本次请求的 `trace_id`、`run_id`，主路径及 legacy 兜底共用这两个 ID
2. 解析、计划、追问、工具调用、Guardrail、兜底和最终响应写入同一条 Trace
3. `ToolExecutor` 负责执行工具，并自动记录 `tool_call`、`tool_result`、`error`
4. 请求内收集事件，结束时通过 `record_trace_events` 一次提交；Trace 保存失败会提示降级，不重跑业务工具
5. `GET /agent/traces/{trace_id}` 按用户查询 trace 明细

这条链路解决的是“Agent 为什么给出这个结果”的问题，而不是只看最终返回值。

## 查询接口

### `GET /agent/traces/{trace_id}`

用途：

- 查看某次 Agent 运行的完整执行过程
- 定位工具调用是否成功
- 查看状态是否按预期转换
- 查看错误类型、兜底策略和最终输出路径

权限：

- 必须登录
- 只能查询当前用户自己的 trace
- 查询不存在或不属于当前用户的 trace 时返回 `404`

返回结构：

- `trace_id`：一次 Agent 执行链路的追踪 ID
- `run_id`：一次 Agent loop 运行 ID
- `event_count`：事件数量
- `events`：按 `step_index` 和数据库 ID 排序后的事件列表
- `request_ids`、`conversation_ids`、`task_ids`：本次执行关联的评估快照、对话与任务单
- `outcome`：`success`、`clarification`、`failed` 或 `degraded`
- `timings`：本次处理及各阶段计时

事件字段：

- `event_type`：事件类型，如 `parse`、`plan`、`clarification`、`tool_call`、`tool_result`、`error`、`fallback`、`stage`、`final_response`
- `status_before` / `status_after`：状态转换前后
- `tool_name`：调用的工具名
- `latency_ms`：工具耗时
- `input_summary` / `output_summary`：脱敏后的输入输出摘要
- `error_code`：错误类型
- `metadata`：错误分类、恢复动作、兜底来源等扩展信息

## 业务结果关联

普通 Loop 评估会复用天气及规则计算结果，保存请求、天气快照、规则快照和最终结论，并组装 `composed` 输出。
`/agent/query` 返回的 `request_id`、`conversation_id`、`trace_id` 可分别用于查询历史、对话和执行过程。
对话列表也返回 `request_id` 和 `trace_id`；历史评估返回 `trace_id`。新保存的普通评估按用户归属校验，其他用户不能通过请求 ID 读回。

历史快照写入失败时，保留已计算的规则结论，`request.persistence_status` 为 `failed` 且不返回不存在的 `request_id`。
知识建议或解释失败时可回退为规则结果模板；对话或 Trace 保存失败同样不重跑天气请求和已完成的工具。

本次新增数据库版本 `c6a2f41d8e90`，运行前执行 `python -m alembic upgrade head`。
旧记录的关联字段保持空值，不根据历史日志猜测关联关系；原有无归属公开评估的读取行为保持兼容。

## 分段计时

计时使用单调时钟，按请求隔离，复用现有工具计时。`timings.stages` 按实际执行情况包含：

- `context_read`、`context_merge`、`parser`、`planner`
- `tool`、`weather`、`weather_http`、`rules`
- `history_write`、`session_write`、`profile_write`、`knowledge`、`composition`、`llm`

每项记录 `calls`、`failures`、`duration_ms` 和 `self_ms`。
`failures` 统计该阶段抛出异常的次数；工具返回业务失败、追问和降级分别以工具结果及 `outcome` 判断，不能只用异常次数代表业务成功率。
`duration_ms` 包含嵌套阶段，不能将所有阶段直接相加；`self_ms` 扣除已计时的直接子阶段。
例如解析包含一次 LLM 调用时，解析总耗时包含 LLM 耗时，解析自身耗时会扣除该调用。
`weather` 包含客户端重试和退避，`weather_http` 单独计量每次实际 HTTP 尝试，失败尝试也会计数。
未执行的阶段不生成虚假的零耗时样本。

`processing_ms` 从 Agent 入口计时，到业务处理和结果组装结束为止，不包含最后的对话、Trace 提交以及 HTTP 序列化和网络传输。
因此它用于定位后端处理阶段，不替代从客户端测得的端到端延迟。
这些数据先通过现有后端接口返回，当前没有新增展示页面或跨用户查询权限。

请求正常退出后才提交缓冲事件；进程被强制终止前未提交的 Trace 不保证保留。

## 验收方式

在现有 pytest 内覆盖普通评估关联、追问及续接、天气超时、附属保存失败、跨用户权限和并发计时隔离。
天气使用固定的 HTTP 回放，LLM 分段计时使用模拟 HTTP 响应；这些用例验证记录正确性，不用于声称真实供应商的响应性能。

## 隐私边界

trace 用于排查问题，但不能无边界记录原始数据。

当前策略：

- token、password、authorization、api_key、phone 等敏感字段会被替换为 `[REDACTED]`
- 长文本会被截断，避免日志和 trace 中保存过多原始输入
- trace 查询按 `user_id` 过滤，不提供跨用户查询入口

## 与日志的区别

日志主要用于运行时排查：

- 适合看系统什么时候报错
- 适合看服务整体运行状态
- 适合接入控制台或日志平台

trace 主要用于解释 Agent 决策链路：

- 适合看 Agent 经过了哪些状态
- 适合看调用了哪些工具
- 适合看为什么进入兜底
- 适合复盘某一次具体用户请求

两者互补。日志解决“系统层面发生了什么”，trace 解决“这次 Agent 是怎么做出结果的”。

## 2026-12-01：统一记录方式与内容补齐

本轮检查执行事实的记录、关联和回查。固定业务场景用于触发路径；不新增意图准确率、业务结论或延迟阈值。

### 统一字段与生命周期

- 每次实际执行使用一致的 `trace_id`、`run_id`、`user_id`、`session_id`。事件 `step_index` 是收集顺序；并行分支的实际先后看发生时间及分支标识。
- 新事件有 UTC `occurred_at`，数据库 `created_at` 仍表示保存时间。迁移 `f2b6d8a40c17` 为旧记录保留空发生时间，前端显示“入库”，不伪造历史发生时间。
- metadata 使用 `schema_version=1` 和 `entrypoint` 标明描述版本、入口。正常、追问、拒绝和异常以唯一 `final_response` 结束，包含 `outcome`。
- 收集关闭后不再接收迟到事件；同一收集器成功保存后不重复插入。总请求超时复用已收集的过程，使用同一结束方式和原请求剩余的保存预算。
- 已经进入数据库提交的执行记录保持其终态；提交确认与调用方超时有交叉时，不能声称撤销已开始的提交。保存状态为 `pending` / `saving` / `saved` / `failed`，返回时尚未确认保存的状态不等同于保存成功。
- `unfinished_calls` 描述结束时没有收到结果的已记录调用；`interrupted` 标识超时或未结束调用。它不表示后台线程或外部供应商已被物理终止。工具子线程未及时返回的内部缓冲不保证合并进主 Trace；外层调用、超时及中断事实仍被记录。

### 入口与关联范围

Agent `/agent/query` 沿用原响应，在 `agent_runtime.trace_persistence_status` 返回保存状态。幂等命中已有完整响应时返回原 Trace，不重复执行或重写业务记录。

登录后的任务创建、编辑、状态修改、评估、推荐、选窗和复核接口接入同一收集方式，响应头返回 `X-Trace-Id` 和 `X-Trace-Persistence`，可从 `/agent/traces/{trace_id}` 回查。错误响应也保留可用的 Trace 响应头。没有解析和规划的直接入口不产生虚构的解析、规划事件。参数校验或身份认证在进入操作之前拒绝的请求不生成业务 Trace。

直接创建接口的幂等重试仍可记录本次 HTTP 操作，事件明确标注 `source=idempotency, action=replay`，返回的业务快照和版本保持原值。复核调用边界由实际 Agent 工具调用或 HTTP 操作记录，避免执行完成后再补写第二组调用事件。

任务存在性与归属确认后绑定 `task_id`，写入 Trace 和对话的已有关联列。Trace 详情不再仅通过评估请求反查任务，任务详情可聚合建单、推荐和选窗等不产生评估快照的执行记录。关联写入不额外修改任务业务版本。任务的既有 `latest_trace_id` 保留评估结果相关语义，全部操作以 `trace_ids` 聚合回查。

公共结构化 `/cruise/*`、匿名 `/nl/parse` 及管理配置操作本轮未接入新的业务 Trace 外层；不能据此宣称所有 HTTP 请求均有完整 Trace。

### 记录内容

- 天气：每次真实 HTTP 尝试的接口路径、地点参数、尝试序号、响应状态或错误类型；不记录 API Key、鉴权头或原始响应体。
- LLM：真实调用的模型、用途、HTTP 状态或失败类型；不记录提示词、凭据或完整模型输出。
- 比选：每个地点的 `branch_id`、地点、开始与结束状态，并保留分支内事件的归属。
- 知识与解释：检索器、索引版本、轮次摘要、改写标记、依据 ID 和数量、无答案原因，以及模型/模板来源和 Guardrail 摘要。

### 回归入口

`tests/trace_assertions.py` 公共检查保存后的事件身份、序号、结束、调用收尾和任务关联；反例检查缺失/重复结束、错误用户、断号与工具结果缺失。

`tests/test_trace_recording.py` 复用固定 HTTP 天气回放和真实业务工具，补齐基础路由及任务五步流程的记录对账。已有单地点评估、离线模型夹具、直接任务 API、执行预算和数据库迁移场景追加 Trace 检查。前端 `trace-timeline.spec.ts` 检查切换记录、旧响应迟到时的时间线归属。

这些测试不访问真实模型、天气服务，也不代表已在生产数据库部署新迁移。进程强制终止前尚未提交的缓冲记录仍不保证保存。

2026-12-01 本地验证（基于 `eeeac3e` 的本轮变更，以下为提交前验证记录）：

- 后端完整 SQLite 回归：**589 passed、5 skipped**；五个跳过项是 opt-in 真实模型场景。离线模型夹具实际执行并检查 Trace。
- 前端：lint、build、Node **6 passed**、Playwright **12 passed**；包含两条 Trace 时间线切换/迟到响应场景。
- 数据库：临时 SQLite 覆盖新建、升级和旧 Trace 的空发生时间兼容。新增 Trace 用例已纳入 PostgreSQL CI 选测，本轮未在本机执行 PostgreSQL 或远程 Actions。
- 首轮全量遇到本机 RAG 延迟门禁波动，隔离复测及最终全量通过，阈值未修改。超时场景在线程预热后继续使用原短时限断言；持久化终止的用例延长故障等待并给足现有 250ms 保存窗口，仍强制触发超时及验证迟到线程不改写。生产请求预算未修改。
- 保存调用报错不保证事务一定未提交；同一收集器重试会先检查已有结束记录，避免提交确认丢失后重复写入。
