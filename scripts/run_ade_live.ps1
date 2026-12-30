param([Parameter(Mandatory=$true)][string]$ModelDir,[switch]$Paid,[switch]$RetryErrors,[switch]$Integrated)
$extra = @()
if ($RetryErrors) { $extra += "--retry-errors" }
if (!$Paid) {throw "Real DeepSeek usage requires -Paid"}
$ErrorActionPreference="Stop"
Set-Location -LiteralPath (Split-Path $PSScriptRoot -Parent)
$ModelDir=(Resolve-Path -LiteralPath $ModelDir).Path
$out=(New-Item -ItemType Directory -Force -Path evals/rag/documents/ade).FullName
if ($Integrated) {
    if ($RetryErrors) {throw "Integrated run does not retry"}
    $extra += "--integrated"
    $out=(New-Item -ItemType Directory -Force -Path (Join-Path $out integrated)).FullName
}
$secret=Get-Content .env | Where-Object {$_ -match '^DEEPSEEK_API_KEY='} | Select-Object -First 1
if (!$secret) {throw "Missing DeepSeek key"}
$env:DEEPSEEK_API_KEY=($secret -split '=',2)[1].Trim().Trim('"').Trim("'")
$pw=[guid]::NewGuid().ToString('N')
$name="rag-test-"+$pw.Substring(0,8)
docker network create $name | Out-Null
if ($LASTEXITCODE) {throw "Network failed"}
try {
  $cid=docker run --pull never --rm -d --name $name --network $name -e POSTGRES_PASSWORD=$pw -e POSTGRES_DB=rag_index_test -e POSTGRES_USER=postgres paradedb/paradedb@sha256:0cf32f28d852957549d95db28da7d8de9a5a73ccd52dedba5d8ad789cfc91f3e
  if ($LASTEXITCODE) {throw "DB failed"}
  for ($i=0;$i -lt 35;$i++){docker exec $cid pg_isready -h 127.0.0.1 -U postgres -d rag_index_test | Out-Null; if(!$LASTEXITCODE){break}; Start-Sleep 1}
  docker run --pull never --rm --network $name --entrypoint python `
    -v "${ModelDir}:/models:ro" -v "${PWD}/app:/app/app:ro" -v "${PWD}/scripts:/app/scripts:ro" `
    -v "${PWD}/data/knowledge/advice_rules.json:/app/data/knowledge/advice_rules.json:ro" `
    -v "${PWD}/evals/rag:/fixtures:ro" -v "${out}:/out" `
    -e DEEPSEEK_API_KEY -e LLM_PROVIDER=deepseek -e LLM_MODEL=deepseek-v4-flash -e LLM_ENABLED=true `
    -e RAG_PG_BACKEND=parade -e RAG_POLICY_ARTICLES_V2=1 -e RAG_EF1B_ENABLED=true -e RAG_SINGLE_PASS_ENABLED=true `
    -e RAG_PG_INDEX_ENABLED=1 -e RAG_PG_AUTO_INDEX=1 -e RAG_LLM_EVIDENCE_ENABLED=true -e RAG_BGE_MODEL_DIR=/models `
    -e LANGSMITH_TRACING=false -e LANGCHAIN_TRACING_V2=false -e AUTO_MIGRATE_ON_STARTUP=false `
    -e POSTGRES_HOST=$name -e "DATABASE_URL=postgresql+psycopg://postgres:$pw@$name/rag_index_test" `
    drone-agent-rag-bge:single-pass -u -m scripts.ade_live --paid @extra
  $result=$LASTEXITCODE
} finally {
  if ($cid) {docker stop $cid | Out-Null}
  docker network rm $name | Out-Null
}
exit $result
