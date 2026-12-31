param([Parameter(Mandatory=$true)][string]$ModelDir, [ValidateSet(21,50,100,167)][int]$N=21,[switch]$Business250,[ValidateSet("S6","S7")][string]$Chinese,[switch]$Adapted)
if ($Adapted) { $Chinese='S7' }
if ($Chinese) { $N=167; $Business250=$true }
$ErrorActionPreference="Stop"
Set-Location -LiteralPath (Split-Path $PSScriptRoot -Parent)
$testFile="tests/test_pg_scale150.py"
$ModelDir = (Resolve-Path -LiteralPath $ModelDir).Path
if (!(Test-Path -LiteralPath (Join-Path $ModelDir 'embedding/model.safetensors'))) {
    throw "Missing local BGE embedding model"
}
$pw=[guid]::NewGuid().ToString('N')
$name="rag-test-"+$pw.Substring(0,8)
docker network create --internal $name | Out-Null
if ($LASTEXITCODE -ne 0) {exit 1}
$cid=docker run --pull never --rm -d --name $name --network $name `
  -e POSTGRES_PASSWORD=$pw `
  -e POSTGRES_DB=rag_index_test `
  -e POSTGRES_USER=postgres paradedb/paradedb@sha256:0cf32f28d852957549d95db28da7d8de9a5a73ccd52dedba5d8ad789cfc91f3e
if ($LASTEXITCODE -ne 0) {docker network rm $name | Out-Null; exit 1}
try {
for ($i=0;$i -lt 35;$i++){docker exec $cid pg_isready -h 127.0.0.1 -U postgres -d rag_index_test | Out-Null; if($LASTEXITCODE -eq 0){break}; Start-Sleep 1}
docker exec $cid psql -U postgres -d rag_index_test -Atc "select version();select name,default_version from pg_available_extensions where name in ('vector','pg_search')"
docker run --pull never --rm --network $name `
  -e POSTGRES_HOST=$name `
  -e LANGSMITH_TRACING=false `
  -v "${ModelDir}:/models:ro" `
  -v "${PWD}/data/knowledge/advice_rules.json:/app/data/knowledge/advice_rules.json:ro" `
  -v "${PWD}/main.py:/app/main.py:ro" --entrypoint python `
  -v "${PWD}/app:/app/app:ro" `
  -v "${PWD}/tests:/app/tests:ro" `
  -v "${PWD}/scripts:/app/scripts:ro" `
  -v "${PWD}/evals/rag/retrieval_experiments/rag-bcde-20261220/frozen.json:/cases.json:ro" `
  -v "${PWD}/evals/rag:/fixtures:ro" `
  -e RAG_POLICY_ARTICLES_V2=1 -e SCALE150_N=$N -e RAG_RERANK_SPOKEN_ENABLED=true -e BIZ250=$([int]$Business250.IsPresent) `
  -e CN250=$Chinese -e S7_ADAPTED=$([int]$Adapted.IsPresent) `
  -e RAG_PG_BACKEND=parade `
  -e RAG_PG_AUTO_INDEX=1 `
  -e RAG_EF1B_ENABLED=true `
  -e RAG_SINGLE_PASS_ENABLED=true `
  -e RAG_PG_INDEX_ENABLED=1 `
  -e RAG_LLM_EVIDENCE_ENABLED=false `
  -e SESSION_MEMORY_BACKEND=database `
  -e NL_PARSER_MODE=rule `
  -e AGENT_RUNTIME_MODE=loop `
  -e AUTO_MIGRATE_ON_STARTUP=false `
  -e LANGCHAIN_TRACING_V2=false `
  -e LLM_ENABLED=false `
  -e PYTHONDONTWRITEBYTECODE=1 `
  -e "DATABASE_URL=postgresql+psycopg://postgres:$pw@$name/rag_index_test" drone-agent-rag-bge:single-pass -m pytest -s -q --tb=short -p no:cacheprovider $testFile --disable-warnings
$result=$LASTEXITCODE
} finally {docker stop $cid | Out-Null; docker network rm $name | Out-Null}
exit $result
