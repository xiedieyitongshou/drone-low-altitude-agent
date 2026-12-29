# Run the optional E-F1-B regression in disposable containers. Requires an existing BGE image.
param(
    [string]$ModelDir = $env:RAG_BGE_HOST_DIR,
    [string]$Image = 'drone-agent-rag-bge:local'
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$models = (Resolve-Path -LiteralPath $ModelDir).Path
$out = (New-Item -ItemType Directory -Path "$repo/data/eval-reports/ef1b-$(Get-Date -Format yyyyMMdd-HHmmss)").FullName
$mounts = @{
    '/app/app' = "$repo/app"
    '/app/scripts' = "$repo/scripts"
    '/published' = "$repo/data/knowledge"
    '/models' = $models
    '/fixtures' = "$repo/evals/rag/retrieval_experiments"
    '/history' = "$repo/docs/evidence/rag-optimization/rag-e1plus-20261220"
    '/questions.json' = "$repo/evals/rag/multi_query/questions.json"
    '/ef1b_reference.json' = "$repo/evals/rag/multi_query/ef1b_reference.json"
}
$options = @()
foreach ($entry in $mounts.GetEnumerator()) {
    $options += @('--mount', "type=bind,source=$($entry.Value),target=$($entry.Key),readonly")
}
foreach ($suite in 'original','numeric') {
    docker run --rm --pull never --network none --read-only --cpus 2 --memory 3g --workdir /tmp `
        --tmpfs /tmp:rw,nosuid,size=512m -e LLM_ENABLED=false -e KNOWLEDGE_RETRIEVER=bm25 `
        -e PYTHONPATH=/app:/app/scripts -e OMP_NUM_THREADS=2 -e HF_HUB_OFFLINE=1 `
        -e TOKENIZERS_PARALLELISM=false -e RAG_E1_PLUS_ENABLED=false -e RAG_EF1B_ENABLED=true -e RAG_SINGLE_PASS_ENABLED=false `
        -e RAG_BGE_MODEL_DIR=/models @options --mount "type=bind,source=$out,target=/out" `
        --entrypoint python $Image -B -u /app/scripts/rag_ef1b_regression.py $suite
    if ($LASTEXITCODE -ne 0) { throw "E-F1-B regression failed for $suite. See $out" }
}
Write-Output $out
