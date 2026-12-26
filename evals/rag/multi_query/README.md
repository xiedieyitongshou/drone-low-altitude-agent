# 多问法与批次稳定性实验

[四轮实验报告](../../../docs/evidence/rag-optimization/multi-query-20261226/README.md)包含混淆矩阵、逐题记录和计时分布。脚本沿用历史实验分组，按运行顺序交叉核对上一轮。正式服务不导入这些脚本。

## 复算已保存的结果

从仓库根目录运行，使用 Python 3.11 标准库，无需 Docker、模型、密钥或本地知识库。脚本在临时目录解压原始记录，独立生成并核对 28 个 CSV 的全部单元格。保留 Python 断言。

```powershell
python -B -X utf8 evals/rag/multi_query/replay.py
```

## 重新运行推理

原实验使用 Windows Docker Desktop、本机已有的发布镜像、已发布知识快照和两组 BGE 文件。镜像 ID 固定在启动脚本中，模型与镜像未随 Git 提交。需要 [E1+ 运行环境](../../../docs/rag-e1-plus.md) 和与历史实验版本一致的 data/knowledge 目录。脚本校验模型和样本摘要，不能用新建的其他版本快照替代。

先将 RAG_BGE_HOST_DIR 指向包含 embedding 和 reranker 的模型根目录。选一个尚不存在的工作目录，以下命令在项目根目录执行。每轮均先跑 launch.ps1，额外诊断使用该轮的输出目录。脚本仅挂载副本输出目录为可写，原库只读。若缺少历史运行环境可直接复算已存结果。

```powershell
$work = 'data/eval-reports/multi-query-new'
python -B -X utf8 evals/rag/multi_query/replay.py --prepare $work
if ($LASTEXITCODE -ne 0) { throw 'Preparation failed' }
foreach ($stage in 'eabcd-20261226-022645','e-e-20261226-115557','e-ef-20261226-132813','ef123-20261226-143358') {
    $dir = Join-Path $work $stage
    & "$dir/launch.ps1"
    if (Test-Path "$dir/batch.ps1") { & "$dir/batch.ps1" }
    if (Test-Path "$dir/stress.ps1") { & "$dir/stress.ps1" }
    $script = if (Test-Path "$dir/groups.py") { 'groups.py' } else { 'report.py' }
    python -B -X utf8 "$dir/$script"
    if ($LASTEXITCODE -ne 0) { throw "Analysis failed for $stage" }
}
```

每个子目录保留对应轮次的推理逻辑，便于追溯变化。归档版统一了输入路径，去除了本机环境文件摘要检查、正式容器探测和重复 ZIP 打包。各组只在临时进程中替换实验函数。E-F2 和 E-F3 的临界区间分别为闭区间 [0.45, 0.55] 和 [0.40, 0.60]。
