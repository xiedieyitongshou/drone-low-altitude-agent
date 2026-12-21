param(
    [Parameter(Mandatory=$true)][string]$Models,
    [Parameter(Mandatory=$true)][string]$Output,
    [ValidateRange(1,6)][int]$Rounds = 3
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$modelsDir = (Resolve-Path -LiteralPath $Models).Path
$out = (New-Item -ItemType Directory -Path $Output).FullName
$image = 'sha256:d3d026472ae11ae782a74610412205c43a3ba7f481194b33e62b972f2df8e340'
$common = @(
    'run', '--rm', '--network', 'none', '--read-only', '--cpus', '2', '--memory', '3g',
    '--workdir', '/tmp', '--tmpfs', '/tmp:rw,nosuid,size=240m',
    '-e', 'LLM_ENABLED=false', '-e', 'KNOWLEDGE_RETRIEVER=bm25', '-e', 'PYTHONPATH=/app',
    '-e', 'OMP_NUM_THREADS=2', '-e', 'RAG_BGE_MODEL_DIR=/models',
    '--mount', "type=bind,source=$repo\data\knowledge,target=/published,readonly",
    '--mount', "type=bind,source=$repo\evals\rag\retrieval_experiments,target=/fixtures,readonly",
    '--mount', "type=bind,source=$repo\docs\evidence\rag-optimization\rag-e1plus-20261220,target=/history,readonly",
    '--mount', "type=bind,source=$PSScriptRoot\rag_e1_plus_regression.py,target=/regression.py,readonly",
    '--mount', "type=bind,source=$out,target=/out"
)
$changed = @(
    '--mount', "type=bind,source=$repo\app,target=/app/app,readonly",
    '--mount', "type=bind,source=$modelsDir\embedding,target=/models/embedding,readonly",
    '--mount', "type=bind,source=$modelsDir\reranker,target=/models/reranker,readonly"
)
foreach ($suite in @('original','numeric')) {
    docker @common $image /regression.py $suite reference
    if ($LASTEXITCODE -ne 0) { throw "Reference failed for $suite" }
}
foreach ($suite in @('original','numeric')) {
    docker @common @changed $image /regression.py $suite regression --rounds $Rounds
    if ($LASTEXITCODE -ne 0) { throw "Regression failed for $suite" }
}
python -B -X utf8 (Join-Path $PSScriptRoot 'rag_e1_plus_report.py') $out
if ($LASTEXITCODE -ne 0) { throw 'Report verification failed' }
Write-Output $out
