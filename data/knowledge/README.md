# Knowledge Data

## 知识的适用范围

每条知识可以用 `applicable_scenes` 指定适用的业务功能。种子文件把它放在条目顶层。后台知识管理页面可以在 metadata JSON 中填写 `{"applicable_scenes": ["recommend"]}`，通过原有索引发布流程生效。多个场景取并集。省略该字段或填空列表通常表示不限场景。旧版内置的窗口推荐和多地点比选条目在缺少字段时分别沿用 `recommend` 和 `compare`。

| 请求场景 | 允许的知识类型 | 地点与有效日期 |
| --- | --- | --- |
| 单地评估 `evaluate` | `risk_advice`、`sop` | 评估地点和任务日期 |
| 窗口推荐 `recommend` | `risk_advice`、`sop` | 首选窗口所属地点和开始日期 |
| 多地比选 `compare` | `risk_advice`、`sop` | 首选地点和比选日期 |
| 历史评估 `history` | `risk_advice`、`sop` | 历史任务地点和任务日期 |
| 主动问答 `knowledge` | 可检索以上类型以及 `policy_hint`、`faq` | 结构化地区条件和 `as_of`，未指定日期时按当天判断 |

检索请求未指定 `scene` 时，有 `query` 的请求默认按主动问答处理，其余默认按评估处理。场景与 `task_type` 独立匹配。操作建议和依据片段统一检查适用性，分片在排序前过滤，最终返回前再次校验。日期条件只作用于已发布的条目，不恢复已撤回或未发布的版本。

地区未知时只保留全国或不限定地区的知识。业务结果优先使用标准化地点的 `adm1`、`adm2` 和 `name`。区县级条目应同时填写上级城市 `city` 和具体地区 `region`。直接调用检索接口应显式传入地区条件，查询文本中的地名不能代替这些条件。

业务预警用 `warning_pairs` 传递同一事件的类型和等级，例如 `[["大风", "blue"], ["大雾", "orange"]]`。一条知识要求的类型和等级必须在同一事件中同时满足。单独咨询预警主题仍可使用原有的 `warning_types` 和 `warning_levels`。

### 风险标签和空结果

业务检索优先使用规则命中的风险标签、天气现象和预警事件。例如，大雾对应 `low_visibility`，大风对应 `high_wind`。只有缺少具体风险标签且存在风险描述时才会加载 jieba 分词，按完整词匹配 `app/services/rag_context_mapper.py` 中的 `RISK_TERMS`。因此“高风险预警”本身不会生成大风标签。该流程不改变 BM25 的分词与索引。

没有业务决策、风险标签、风险描述或有效预警时，仅凭地点和任务类型不会启动检索。此时 `retrieval_status` 为 `skipped`，操作建议和依据片段都是空列表。没有推荐窗口或首选地点但存在预警时，仍会核对预警适用条件，不返回需要已有推荐结果的操作流程。带明确问题的主动知识问答不要求先有业务决策。

`advice_rules.json` is the original static knowledge library and is intentionally kept as a migration backup.

Day 128 migration status:

- Source JSON: `data/knowledge/advice_rules.json`
- Target table: `knowledge_documents`
- Import command: `python scripts/import_knowledge_json.py`
- Import behavior: upsert by `id`, set `review_status=approved`, `is_active=true`, and `index_dirty=true`
- Status: migrated successfully into the local default SQLite database on 2026-08-15; the JSON file is kept as a backup seed.

After the database migration is complete, application knowledge management should use the database as the source of truth. Keep this JSON file for rollback, audit, and repeatable seed import.

## 当前 RAG 知识来源与评测边界

同步日期：2026-11-22；依据 11 月 20 日 RAG 重构及当日原始验收，不重新运行。

运行时 `get_default_knowledge_path()` 依次选择：

1. 显式 `KNOWLEDGE_SOURCE_PATH`。
2. 已存在的数据库导出 `data/knowledge/index/knowledge_documents_source.json`。
3. 显式 `ADVICE_KNOWLEDGE_PATH`。
4. 仓库种子 `data/knowledge/advice_rules.json`。

因此，修改种子文件不等于已经更新运行中数据库或数据库导出的索引源。数据库内容仍应通过现有知识管理和索引重建流程维护。

自动 `scripts/rag_eval.py` 固定读取仓库种子，与 `evals/rag/fixtures.json` 的 3 条合成夹具合并，在临时目录建立各检索器索引；不写回数据库，不改运行索引。合成夹具分别验证 FAQ、私有授权和未生效知识，不能作为项目已有真实知识或在线用户数据统计。

11 月 20 日的原有语料 Agent 回放另行保存了语料哈希：有答案 Top-3 命中 6/6、无答案正确兜底 2/2。自动 Eval 与该回放分别报告。[当前 RAG 说明](../../docs/RAG检索与无答案处理说明.md) · [原始证据](../../docs/evidence/rag-applicability-20261120/README.md)
