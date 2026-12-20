param([Parameter(Mandatory=$true)][string]$Knowledge,
    [Parameter(Mandatory=$true)][string]$Opinion)
$ErrorActionPreference='Stop'
$base = $PSScriptRoot
$previous = (Resolve-Path -LiteralPath (Join-Path $base '..\bge-small-zh-20261220')).Path
$published = (Resolve-Path -LiteralPath $Knowledge).Path
$opinion = (Resolve-Path -LiteralPath $Opinion).Path
$image='sha256:d3d026472ae11ae782a74610412205c43a3ba7f481194b33e62b972f2df8e340'
$OutputEncoding=[Text.UTF8Encoding]::new($false)
docker image inspect --format '{{.Id}}' $image
if ($LASTEXITCODE -ne 0) {
    $parents=@{'opinion-backend:local-review'='sha256:433efe9e06d730de14d97a40abf9dad2d9ed3eb3c2972a7129ef0efac0531da0'
               'drone-bge-bench:local-20261220'='sha256:d6717dc97e28b55fb8467c6f32b51baaec13b76701fe1cf2c81f4561198619cf'}
    foreach ($pair in $parents.GetEnumerator()) {
        $observed=docker image inspect --format '{{.Id}}' $pair.Key
        if ($LASTEXITCODE -ne 0 -or $observed -ne $pair.Value) { throw "Review parent image $($pair.Key)" }
    }
    $image='drone-rag-abc:rerun-20261220'
    Get-Content -Raw -Encoding utf8 -LiteralPath (Join-Path $base 'Dockerfile.benchmark') | docker build --network none --pull=false -t $image -
    if ($LASTEXITCODE -ne 0) { throw 'Docker build failed' }
}
$out=Join-Path $base ('replay-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
New-Item -ItemType Directory -Path $out | Out-Null
foreach ($kind in @('tmpfs','bind')) {
    docker run --rm --network none --read-only --cpus 2 --memory 3g --tmpfs /tmp:rw,nosuid,size=240m -e LLM_ENABLED=false -e PYTHONPATH=/app `
        --mount "type=bind,source=$opinion\data\models\embedding,target=/model,readonly" `
        --mount "type=bind,source=$opinion\data\models\reranker,target=/models/reranker,readonly" `
        --mount "type=bind,source=$opinion\app\services\semantic_models.py,target=/opinion/app/services/semantic_models.py,readonly" `
        --mount "type=bind,source=$published,target=/published,readonly" `
        --mount "type=bind,source=$base,target=/bench,readonly" `
        --mount "type=bind,source=$previous\results\bind-cases.json,target=/previous.json,readonly" `
        --mount "type=bind,source=$out,target=/out" $image /bench/run_abc.py $kind 3
    if ($LASTEXITCODE -ne 0) { throw "Benchmark failed in $kind" }
}
python -B -X utf8 (Join-Path $base 'summarize.py') $out
if ($LASTEXITCODE -ne 0) { throw 'Audit failed' }
Write-Output $out
