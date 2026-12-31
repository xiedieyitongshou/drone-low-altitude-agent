# 业务资料来源和评测边界

本轮扩充按可单独追溯的手册主题页、调查条目、自愿报告计数。150 份独立记录包括 75 篇手册章节、48 份事故调查网页摘要和 27 份操作者自述。它们来自三个系列，不能解释为 150 本操作手册或 150 家独立机构。原始快照仅保留在本机 raw/。每条记录的原文 URL、原始文件 SHA-256 和来源见 [sources.csv](sources.csv)。

* [PX4 用户指南](https://docs.px4.io/main/zh/) 使用 [PX4-Autopilot](https://github.com/PX4/PX4-Autopilot/tree/ee997945b7917be068e0427551b4071c628a89dc/docs/zh) 63 页和 [旧版用户指南](https://github.com/PX4/PX4-user_guide/tree/2fa62338099f18fc3092197e856615eca94d2975/zh) 12 页。按路径主题和标题去重，偏向中文与飞行操作章节。正文为中英混排的 Markdown 可读文本，去除了图片、代码块等内容。新旧版本未做适用性筛选。
* [英国 AAIB](https://www.gov.uk/aaib-reports) 选用 GOV.UK 中 DJI 相关调查的公开网页摘要，保留英文正文，未将附件 PDF 作为全文。中文短标题是整理时添加的索引描述。
* [NASA ASRS 无人机报告集](https://asrs.arc.nasa.gov/docs/rpsts/uas.pdf) 选取第 23 期（2026-07-15）50 条记录中的 27 条无人机操作者叙述。按 ACN 追溯同一 PDF 内的独立报告，链接片段标记报告号，核对时请搜索 ACN。只保留首段 Narrative 1 栏，排除回访及摘要。中文短标题由整理者添加。ASRS 是去标识化自愿报告，不能据此推断事故率或视为经核实的操作规范。原站可能更新同名 PDF。
* 资料只用于离线检索测试。原始文档中可能有过时内容、自述错误及不适用地域的规定，不宜直接用作飞行建议。

## 复现

在仓库根目录设置 PowerShell 变量 $ModelDir 为现有 BGE 模型目录。测试直接使用 library.json 与 gold.json，无需重新下载，也不会调用 DeepSeek。

```powershell
pwsh -NoProfile -File scripts/run_scale150.ps1 -ModelDir $ModelDir -N 167 -Business250 | Tee-Object evals/rag/business250/experiment.log
.venv/Scripts/python.exe -m scripts.report_business250
```

入库材料沿用 S4 的 17 条种子与 150 份法规。手册映射为 sop，事故与经验映射为 risk_advice。业务资料保留原文语言，未补充新口语问法。切片、BGE、PostgreSQL 混合召回、D 方案、置信度阈值和返回数量沿用 S4。测试记录候选 ID 和耗时，未干预排序。基线使用上一轮 S4 日志。

原有 150 题包含 109 个正例和 41 个负例，6 个结构化正例另可排除。新增题是依据来源编写的中文定向查询，含 80 个正例和 20 个预期无答案题，不代表真实流量分布。新正例通过人工选择原文定位词映射切片，同页多处表达同一事实时允许命中任一指定切片。历史多证据题仍须覆盖所有目标。新增负例多为库中没有的具体信息，与原有困难负例分开解读。

文档命中按实际返回前三个切片的父文档 ID 计算，不去重后补位。切片命中使用预先标注的 ID，未对其他可替代段落做全面复核。负例仅统计本地是否返回候选。单次串行检索耗时不含预热、建库、外部审核及答案生成。
