param([Parameter(Mandatory=$true)][string]$Knowledge,
    [Parameter(Mandatory=$true)][string]$ModelDir
)
$ErrorActionPreference = 'Stop'
$source = (Resolve-Path -LiteralPath $Knowledge).Path
$base = (Resolve-Path -LiteralPath $PSScriptRoot).Path
$model = (Resolve-Path -LiteralPath $ModelDir).Path
if ((Get-FileHash -LiteralPath (Join-Path $model 'model.safetensors')).Hash -ne '354763b9b1357bc9c44f62c6be2276321081ed2567773608c0d0785b61d5a026') {
    throw 'Unexpected model weights'
}
$image = 'sha256:d6717dc97e28b55fb8467c6f32b51baaec13b76701fe1cf2c81f4561198619cf'
docker image inspect --format '{{.Id}}' $image
if ($LASTEXITCODE -ne 0) {
    $inputs = @{ 'drone-low-altitude-agent-app:latest'='sha256:e49e286a69a09f0f0e9271b50efcdd2846bf167f542a87107cefb2cb34731159'
                 'opinion-backend:local-review'='sha256:433efe9e06d730de14d97a40abf9dad2d9ed3eb3c2972a7129ef0efac0531da0' }
    foreach ($entry in $inputs.GetEnumerator()) {
        $id = docker image inspect --format '{{.Id}}' $entry.Key
        if ($LASTEXITCODE -ne 0 -or $id -ne $entry.Value) { throw "Base image missing or changed: $($entry.Key)" }
    }
    $image = 'drone-bge-bench:local-20261220-replay'
    Get-Content -Raw -Encoding utf8 (Join-Path $base 'Dockerfile.benchmark') | docker build --network none --pull=false -t $image -
    if ($LASTEXITCODE -ne 0) { throw 'Unable to prepare the offline image' }
}
$out = Join-Path $base ('replay-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
New-Item -ItemType Directory -Path $out | Out-Null
foreach ($kind in @('tmpfs','bind')) {
    $n = if ($kind -eq 'tmpfs') { 9 } else { 6 }
    docker run --rm --network none --read-only --cpus 2 --memory 3g --tmpfs /tmp:rw,nosuid,size=200m `
        -e LLM_ENABLED=false -e PYTHONPATH=/app --mount "type=bind,source=$model,target=/model,readonly" `
        --mount "type=bind,source=$source,target=/published,readonly" --mount "type=bind,source=$base,target=/bench,readonly" `
        --mount "type=bind,source=$out,target=/out" $image /bench/benchmark.py $kind $n
    if ($LASTEXITCODE -ne 0) { throw "Failed during $kind" }
}
Write-Output $out
