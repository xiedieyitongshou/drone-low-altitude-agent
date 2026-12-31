param([Parameter(Mandatory=$true)][string]$ModelDir,[switch]$Paid,[switch]$AgentOnly,
      [string]$OutputDir=".local/s7-e2e")

if (!$Paid) {throw "Requires -Paid"}
$ErrorActionPreference="Stop"
Set-Location -LiteralPath (Split-Path $PSScriptRoot -Parent)
$ModelDir=(Resolve-Path -LiteralPath $ModelDir).Path
$out=(New-Item -ItemType Directory -Force -Path $OutputDir).FullName
if ($AgentOnly) { $out=(New-Item -ItemType Directory -Force -Path (Join-Path $out hybrid)).FullName }
if (Test-Path (Join-Path $out 'usage.jsonl')) {throw "Use a fresh results directory to avoid mixing runs"}
$oldKey=$env:DEEPSEEK_API_KEY
$secret=Get-Content .env | Where-Object {$_ -match '^DEEPSEEK_API_KEY='} | Select-Object -First 1
if (!$secret) {throw "Missing DeepSeek key"}
$pw=[guid]::NewGuid().ToString('N')
$name="rag-test-"+$pw.Substring(0,8)
docker network create $name | Out-Null
if ($LASTEXITCODE) {throw "Network failed"}
try {
  $env:DEEPSEEK_API_KEY=($secret -split '=',2)[1].Trim().Trim('"').Trim("'")
  $cid=docker run --pull never --rm -d --name $name --network $name -e POSTGRES_PASSWORD=$pw -e POSTGRES_DB=rag_index_test -e POSTGRES_USER=postgres paradedb/paradedb@sha256:0cf32f28d852957549d95db28da7d8de9a5a73ccd52dedba5d8ad789cfc91f3e
  if ($LASTEXITCODE) {throw "DB failed"}
  for ($i=0;$i -lt 35;$i++){docker exec $cid pg_isready -h 127.0.0.1 -U postgres -d rag_index_test | Out-Null; if(!$LASTEXITCODE){break}; Start-Sleep 1}
  docker run --pull never --rm --network $name --entrypoint python `
    -v "${ModelDir}:/models:ro" -v "${PWD}/app:/app/app:ro" -v "${PWD}/scripts:/app/scripts:ro" `
    -v "${PWD}/data/knowledge/advice_rules.json:/app/data/knowledge/advice_rules.json:ro" `
    -v "${PWD}/main.py:/app/main.py:ro" -v "${PWD}/evals/rag:/fixtures:ro" `
    -e RAG_RERANK_SPOKEN_ENABLED=true -e AGENT_RUNTIME_MODE=loop -e NL_PARSER_MODE=hybrid `
    -e SESSION_MEMORY_BACKEND=database -e AGENT_ONLY=$([int]$AgentOnly.IsPresent) `
    -e PYTHONDONTWRITEBYTECODE=1 -v "${out}:/out" `
    -e DEEPSEEK_API_KEY -e LLM_PROVIDER=deepseek -e LLM_MODEL=deepseek-v4-flash -e LLM_ENABLED=true `
    -e RAG_PG_BACKEND=parade -e RAG_POLICY_ARTICLES_V2=1 -e RAG_EF1B_ENABLED=true -e RAG_SINGLE_PASS_ENABLED=true `
    -e RAG_PG_INDEX_ENABLED=1 -e RAG_PG_AUTO_INDEX=1 -e RAG_LLM_EVIDENCE_ENABLED=true -e RAG_BGE_MODEL_DIR=/models `
    -e LANGSMITH_TRACING=false -e LANGCHAIN_TRACING_V2=false -e AUTO_MIGRATE_ON_STARTUP=false `
    -e POSTGRES_HOST=$name -e "DATABASE_URL=postgresql+psycopg://postgres:$pw@$name/rag_index_test" `
    drone-agent-rag-bge:single-pass -u -m scripts.s7_e2e --paid
  $result=$LASTEXITCODE
} finally {
  $env:DEEPSEEK_API_KEY=$oldKey
  if ($cid) {docker stop $cid | Out-Null}
  docker network rm $name | Out-Null
}
exit $result
