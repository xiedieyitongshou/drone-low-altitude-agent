# 飞行任务与知识问答的会话上下文

semantic_v2 默认启用。设置 `KNOWLEDGE_CONTEXT_ENABLED=false` 并重建应用容器即可关闭。semantic_v1 不读取新协议。旧会话中没有记录的知识主题需要重新提供。无需迁移任务表。

| 用户输入 | 会话变化 | 预期调用 |
| --- | --- | --- |
| 明天 14 点到 16 点适合做无人机巡检吗？ | 飞行草稿缺地点 | 追问地点 |
| 本地报备政策 | 保存知识主题，保留飞行草稿 | 追问城市 |
| 深圳 | 将深圳写入知识问题的 city | query_knowledge_snippets，查询词为本地报备政策 |
| 飞行地点填广州 | 将广州写入飞行请求的 location，沿用原时段、巡检类型 | evaluate_flight_risk |

`knowledge_context` 保存最近一个知识问题的原文、检索主题、适用城市、任务类型、适用日期和是否缺城市。`dialogue_focus` 记录当前业务和等待补充的业务。知识插问会使待创建确认失效。明确取消单项业务只清理对应会话数据，不删除任务单。

排障时先看 Trace 中 context_transition 的 domain、topic_mode、location_scope、missing_fields 和 field_sources，再核对工具实际入参。检索返回 fallback 或证据审核失败时，即使城市正确也不能据此认定当地政策有知识库依据。

确定性回归见 tests/test_dialogue_v2.py。在已有的隔离 PostgreSQL 实测环境中，同时启用 PG_AGENT_LIVE=1、PG_AGENT_EXTERNAL=1、PG_DIALOGUE_TEST=1 和上述上下文开关可运行 tests/test_pg_agent_live.py 的交叉对话场景。该测试会导入数据并调用外部服务，只能使用一次性测试库。
