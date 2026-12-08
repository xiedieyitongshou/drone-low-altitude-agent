# 2026-12-08 解析语义一致性校验回归

本轮增加三种机制：规则字段交叉检查、上下文一致性检查、实际条件展示与编辑入口。行为及 API 见 [实现说明](../../LLM解析语义一致性校验说明.md)，机器结果与文件指纹见 [summary.json](summary.json)。

## 结果

| 验证 | 结果 | 范围 |
|---|---|---|
| 后端全套 | 639 passed、5 skipped | 五个真实 DeepSeek 场景按默认配置跳过；其他收集场景通过 |
| 最终后端专项 | 80 passed | 39 个语义单元场景、12 个新增语义接口场景，以及解析兼容、现有 Trace 和离线模型入口 |
| Chromium | 5 passed | 实际条件、冲突提示、编辑与重新提交、未验证/待核对状态、移动端布局 |
| 前端已有工具单元测试 | 6 passed | 幂等提交、恢复、任务版本等既有工具逻辑 |
| 前端 build / lint | 均通过 | TypeScript、Vite 与 oxlint |

全量通过后，地点残余文本清理从重复正则分支改为有长度上限的逐词处理，并新增一个长输入用例；最终再次执行上述 80 项专项，全部通过。全套与最终专项日志分别保留，未把新增的一项混入先前全套的计数。

全套出现 24 条依赖弃用/Pydantic 序列化等既有 warning，最终专项有 1 条 Starlette/httpx 弃用 warning；未引发断言失败，本次没有修改依赖或业务响应 Schema 来消除这些历史警告。

## 语义错误与误拦截的固定样例

| 指标 | 分母 | 实际结果 |
|---|---|---|
| 错误放行 | `test_schema_valid_semantic_mutations_are_rejected` 的 5 个字段变异：地点、日期、开始时间、结束时间、任务类型 | 5 个均拦截，错误放行 0/5 |
| 正确表达误拦截 | `test_correct_candidates_are_not_rejected` 的 7 个正确候选：标准/相对日期、市名后缀、跨夜、汉字时间及否定后更正等 | 7 个均接受，误拦截 0/7 |

这两组是具名的固定测试分组，不是通用自然语言准确率。接受候选也不代表其所有字段都已被规则验证；未覆盖的汉字时间等仍明确记录为 `unverified`。

其他语义单元用例单独覆盖错误操作、条件继承、日期保持/修改、错误当前任务、窗口序号、多个日期、无明确替代的否定、非法显式日期/时刻、新建任务不得复制旧条件、默认任务类型、待核对状态及长输入。

## 接口和状态断言

模型使用固定 JSON 夹具，天气使用 httpx MockTransport，数据库为隔离 SQLite，会话为内存存储。实际执行鉴权、Orchestrator、AgentLoop、业务工具、持久化和 Trace 查询。

- `llm/hybrid` 下，合法 JSON 的错误地点、日期、类型或操作都触发追问，不执行工具/天气，不增加评估或任务记录。
- 部分模型结果仍有缺参时，也先检查已提取字段；legacy 路径同样拦截语义冲突。
- 冲突后的补参只使用检查一致的草稿；用户只回复“好，继续”时，即使模型返回看似正确的地点，也继续追问。
- 规则回退或切换规则模式不能绕过尚未完成的语义核对。
- 正常补充条件后能够完成业务，响应 `parsed` 与工具最终 `request` 的地点、日期、时段和类型逐项相同。
- 对已有评估的条件修改发生上下文冲突时，不增加天气调用或评估记录，保留已有业务结果。
- 冲突保留可查询的 clarification Trace、逐字段检查事件及对话记录；不是禁止所有数据库写入。

## 浏览器断言

五个 Chromium 场景使用隔离 API 响应，验证：实际条件和继承标识可见；编辑只填回原文并聚焦，不自动发送；用户可修改后再次提交；冲突时提示尚未执行；未覆盖条件不展示成已验证；移动端面板不超出屏幕；工具实际请求优先于旧 `parsed` 字段；`unverified` 且仍需补充时保持阻断提示。

## 本地证据与执行

原始报告保存在 Git 忽略目录 `data/eval-reports/semantic-validation-20261208/`：

- `backend.xml`、`backend.log`：639 passed、5 skipped 的全量记录。
- `focused.xml`：增加长输入保护前的 79 项专项。
- `focused-final.xml`：最终 80 项专项。

浏览器最新状态位于 `frontend/test-results/.last-run.json`，HTML 报告位于 `frontend/playwright-report/`；这些文件均留在本地。机器摘要保存原始文件和相关源代码的 SHA-256，公开记录不包含凭据或业务数据库内容。

后端需要在测试进程启动前设置隔离的 `DATABASE_URL`、`SESSION_MEMORY_BACKEND=ttlcache`、`LLM_ENABLED=false` 和 `AUTO_MIGRATE_ON_STARTUP=false`，避免本机 `.env` 的数据库清理配置影响测试。Windows 执行环境还需要允许 TestClient 异步事件循环的本机 socketpair。本轮曾遇到沙箱初始化等待及本机数据库配置继承，已停止对应进程并在隔离环境完成最终记录，不把中断运行计为通过。

```powershell
python -m pytest -q
python -m pytest tests/test_semantic_validation.py tests/test_task_orchestrator_parser_mode.py tests/test_llm_task_parser.py tests/test_deepseek_harness.py tests/test_agent_observability_e2e.py -q
```

在 `frontend` 目录执行：

```powershell
npm run build
npm run lint
npm test
npm run test:e2e -- semantic-validation.spec.ts --workers=1
```

本页记录本机夹具验收；真实 DeepSeek 重测、PostgreSQL/Redis 专项、远程 Actions 和部署不在本次测试范围内。2026-12-02 的真实模型三轮结果属于此前代码，不能用于证明本次新增校验器的真实模型准确率、耗时或稳定性。
