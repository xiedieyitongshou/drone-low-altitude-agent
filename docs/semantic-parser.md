# 自然语言语义解析

自然语言入口复用DeepSeek API或Ollama，将本轮动作、业务意图、字段与原文证据交给程序组装。启用后统一进入Agent Loop：

`/agent/query → 显式上下文 → 单次模型解析 → 字段组装与证据/类型/业务校验 → 追问或Agent计划 → 原业务工具`

## 配置

默认保留legacy策略。启用整套方案：

```dotenv
NL_PARSER_STRATEGY=semantic_v1
NL_PARSER_MODE=llm
LLM_ENABLED=true
LLM_PROVIDER=deepseek
LLM_MODEL=deepseek-v4-flash
LLM_BASE_URL=https://api.deepseek.com
```

API密钥通过环境变量`LLM_API_KEY`或`DEEPSEEK_API_KEY`注入，不提交`.env`。仅解析器使用独立模型时，可以设置`PARSER_LLM_ENABLED/PROVIDER/MODEL/BASE_URL/API_KEY/TIMEOUT_SECONDS`；未设置则复用`LLM_*`，不会自动替换解释或RAG模型。

本地Ollama可使用`PARSER_LLM_PROVIDER=ollama`、`PARSER_LLM_BASE_URL=http://127.0.0.1:11434`和已安装的`PARSER_LLM_MODEL`。容器访问宿主机时应配置容器可达地址。`NL_PARSER_MODE=rule`沿用原规则链路；`NL_PARSER_STRATEGY=legacy`恢复原解析方案。进程需要重新加载配置。

## 契约与字段组装

`semantic_parser_core.py`保留原优化提示词、输出Schema和推理设置，SHA256为`04fb07b4e53117daab86cdc3d6210dda22fade2179a04f46fc28cc3c5523897b`。本轮程序修复没有修改它。Ollama使用JSON Schema，DeepSeek使用JSON mode及相同嵌入Schema；业务语义仍由项目校验。

- 模型返回`action/intent/values/z_evidence`；区分新建、修改、重试、已有任务操作，以及无关、能力外和不明确输入。
- `semantic_assembly.py`先合并比较地点，再核对重试；区分任务记录候选和本次API参数；保留字段来源。组装后不再经过旧地点正则或通用合并器重新解释。
- `semantic_constraints.py`确定性归一化明确日期、星期、时长和单位，检查正整数小时、窗口序号与当前目录。漏提取或不支持的明确约束会追问，不会丢弃约束后执行。
- 知识查询使用`city`，任务使用`location`；用户未提出的政策日期不会因模型自行补值变成必答项。地名缺少可信别名映射时要求原文证据。
- 可信任务ID、窗口ID、版本及推荐搜索授权继续由程序掌握；默认值在工具输入阶段应用，不冒充模型提取字段。
- 有限的业务检查拦截明确多动作、多任务和能力外操作，并检查任务可执行性目标与窗口操作的冲突；否定、引用、窗口主体表达不触发该纠正。该检查不是通用意图分类器，也没有实现自动多任务拆解。

## 上下文与任务版本

SessionMemory持久保存`_semantic_state`已确认状态和`_semantic_pending`待补充草稿。失败更新不覆盖确认状态；补参承接草稿；知识和无关输入保留原任务，新请求隔离。

已完成意图在模型输入中表示为`previous_intent`，待补参请求保留活动`intent`。纯重试沿用已确认操作；本轮明确的新意图不再被retry覆盖。

工具返回的新任务版本同时更新会话和嵌套快照；真实版本冲突后清理各层旧版本和窗口引用，不绕过乐观并发控制。原推荐续查、分页和授权控制保持独立。

## 原集合复跑

测试集固定为153条独立输入、12组三轮对话，共189回合，日期基准2026-12-13。意图、全部业务字段、精确缺项和状态同时正确才通过；后续对话使用该方法实际保存状态，没有金标状态注入。无效输入正确拒绝可通过，格式/网络失败不能算正确拒绝，有效输入多余追问仍失败。

```bash
python scripts/semantic_parser_eval.py --validate-only
python scripts/semantic_parser_eval.py --arm rule
python scripts/semantic_parser_eval.py --arm deepseek
python scripts/semantic_parser_eval.py --arm qwen
```

DeepSeek需要可用API配置并会产生真实请求；千问需要本机Ollama和`qwen3.5-4b-text:q4km`。每种方法单独运行；`--output-dir`可指定新的输出目录，默认写入已忽略的`data/eval-reports/semantic-parser/`。`--pilot`仅预跑，不计完整189成绩。完整结果包含原始模型响应、实际状态、评分差异、耗时和冻结哈希，不包含认证头。

评分函数AST SHA256为`2add40b328f5d05aff28a9c2d946922d6ccdfbdbf9a85ed56beb4aad272e483d`，测试集SHA256为`b92802b243d46e2a30a4f7240be500bc3ecf3348a9ad2abc64fe39ffe512791d`。

## 验证范围

[已保存的验证证据](evidence/semantic-retry-20261214/README.md)：最终DeepSeek原集合188/189，12/12对话组；task-02已修复，本轮units-01仍失败并追问。另有3组真实HTTP会话24/24和容器内211项相关回归。后续发布核验可能追加离线测试记录，单独记录分母。

189回合计至Agent首步计划，未执行天气、任务工具；24回合才包含真实服务、认证、数据库和业务工具。固定样本成绩不能推导任意输入成功率或生产SLA。
