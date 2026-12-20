param([Parameter(Mandatory=$true)][string]$Knowledge,
    [ValidateSet('tmpfs','bind')][string]$Storage='tmpfs',[ValidateRange(1,6)][int]$Rounds=3,[string]$Run='results',[Parameter(Mandatory=$true)][string]$Opinion)
$ErrorActionPreference='Stop'
$base = $PSScriptRoot
$previous = (Resolve-Path -LiteralPath (Join-Path $base '..\rag-abc-reranker-20261220')).Path
$published = (Resolve-Path -LiteralPath $Knowledge).Path
$opinion = (Resolve-Path -LiteralPath $Opinion).Path
$image='sha256:d3d026472ae11ae782a74610412205c43a3ba7f481194b33e62b972f2df8e340'
$OutputEncoding=[Text.UTF8Encoding]::new($false)
docker image inspect --format '{{.Id}}' $image
if ($LASTEXITCODE -ne 0) {throw 'Original image unavailable'}
if ($Run -notmatch '^[a-z0-9][a-z0-9_-]+$') {throw 'Invalid run name'}
$out=Join-Path $base $Run
if (Test-Path -LiteralPath (Join-Path $out "$Storage-cases.json")) {throw 'Use a new run directory'}
New-Item -ItemType Directory -Force -Path $out | Out-Null
$kind=$Storage
    docker run --rm --name drone-bcde-$kind-1220 --network none --read-only --cpus 2 --memory 3g --tmpfs /tmp:rw,nosuid,size=240m -e LLM_ENABLED=false -e PYTHONPATH=/app `
        --mount "type=bind,source=$opinion\data\models\embedding,target=/model,readonly" `
        --mount "type=bind,source=$opinion\data\models\reranker,target=/models/reranker,readonly" `
        --mount "type=bind,source=$opinion\app\services\semantic_models.py,target=/opinion/app/services/semantic_models.py,readonly" `
        --mount "type=bind,source=$published,target=/published,readonly" `
        --mount "type=bind,source=$base,target=/bench,readonly" `
        --mount "type=bind,source=$previous\results\tmpfs-cases.json,target=/previous.json,readonly" `
        --mount "type=bind,source=$previous\results\tmpfs-runtime.json,target=/baseline-runtime.json,readonly" `
        --mount "type=bind,source=$out,target=/out" $image /bench/run_bcde.py $kind $Rounds
    if ($LASTEXITCODE -ne 0) { throw "Benchmark failed in $kind" }
Write-Output $out
