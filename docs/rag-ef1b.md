# E-F1-B 可选检索链路

通过 [正式入口](../app/services/advice_retriever.py) 接入，Agent 的知识工具与内部业务检索共用同一入口。开关只影响检索，解析器和回答生成沿用自己的配置。

| RAG_EF1B_ENABLED | RAG_E1_PLUS_ENABLED | 实际选择 |
| --- | --- | --- |
| 关闭 | 关闭 | 现有检索器和可选 LLM 复核，当前默认 BM25 + 按需 DeepSeek |
| 关闭 | 开启 | E1+ |
| 开启 | 任意 | E-F1-B |

两个开关默认关闭。新开关接受 true、1、yes、on，忽略大小写和前后空白。响应的 retrieval_metadata.pipeline 为 ef1b 时可确认新链路已选中。开启优化链路时若本地模型不可用，会报告 bge_unavailable，不会自动调用外部模型兜底。

## 部署与回退

使用 [E1+ 的可选运行环境](rag-e1-plus.md#可选运行环境) 和同一组本地模型。旧镜像不包含这次新增的代码和问法文件。首次使用需要从当前源码重建基础镜像和 BGE 扩展镜像，在扩展 Compose 中给 app 设置 RAG_EF1B_ENABLED=true 并重建容器。切回原链路时将新开关设为 false，按上表设置旧开关并重建容器。仅修改终端变量不会更新运行中的容器。首次模型加载可能需要十几秒。

## 知识维护

- 按请求锁定已发布的知识版本，从快照源文件生成内存分片、BM25 索引和 BGE 向量。SOP 只有在正好切为正文和备注两段时合并，多步骤仍保留原分片。发布新版本自动使用新视图。磁盘索引和其他链路保持原样。
- [关联问法](../app/services/rag_ef1b_questions.json) 按分片 ID 及标题、正文、备注指纹绑定。指纹使用 Python 的 json.dumps([item.title, item.advice_text, item.notes], ensure_ascii=False) 默认分隔符，取 UTF-8 的 SHA-256。新知识和指纹变化的知识仅按正文重排。更新问法前应检查正文能否回答，经审核后同时更新指纹并重启加载新文件。
- 混合召回、两轮词面判断、访问控制、业务约束和最终数值校验沿用 E1+。两轮词面判断均未通过时，用首轮问题向量选出最相近的关联问法。正文与问法分别单条重排，各占一半，阈值为 0.50。没有问法只用正文。问法只辅助排序，不作为答案证据。
- 现有数值规则不覆盖所有非数值问题。表单、菜单、公式、网址等具体要求可能得到主题相关但不充分的内容。

## 隔离回归

在仓库根目录运行以下命令。脚本只使用本机已有镜像，断网执行，当前代码、正式知识、冻结样本和模型均只读挂载。容器的临时索引不向外发布。

```powershell
$models = (Resolve-Path '../public-opinion-analysis-refactor/backend/data/models').Path
./scripts/rag_ef1b_regression.ps1 -ModelDir $models -Image drone-agent-rag-bge:local
```

固定 100 条原库样本与 48 条数值扩展样本，后者增加 18 篇测试知识。校验 85 条问法、模型文件和原始快照。对照 [B 组逐题基准](../evals/rag/multi_query/ef1b_reference.json) 检查状态、原因、分片顺序、复核路径与命中重排分数，分差须小于 0.000001。任一不符退出失败。输出保存在 data/eval-reports/ef1b-时间戳。通过表示复现历史表现，其中包括已知错误。

[接入回归报告与逐题证据](evidence/rag-optimization/ef1b-20261226/README.md)
