$ErrorActionPreference='Stop'
$repo=(Get-Location).Path
$exp=$PSScriptRoot
$models=(Resolve-Path -LiteralPath $env:RAG_BGE_HOST_DIR).Path
$out=(New-Item -ItemType Directory -Path "$exp/run2").FullName
$image='sha256:85dc0daa08af34dfb6787c7469545a34cc45b53d90595ab10d7fd50bfb380e37'
if ((docker image inspect --format "{{.Id}}" $image) -ne "sha256:85dc0daa08af34dfb6787c7469545a34cc45b53d90595ab10d7fd50bfb380e37"){ throw "Image changed" }
foreach($s in 'original','numeric'){
 docker run --rm --network none --read-only --cpus 2 --memory 3g --workdir /tmp --tmpfs /tmp:rw,nosuid,size=240m -e LLM_ENABLED=false -e KNOWLEDGE_RETRIEVER=bm25 -e PYTHONPATH=/app:/ -e OMP_NUM_THREADS=2 -e HF_HUB_OFFLINE=1 -e TOKENIZERS_PARALLELISM=false -e RAG_E1_PLUS_ENABLED=true -e RAG_BGE_MODEL_DIR=/models --mount "type=bind,source=$repo/data/knowledge,target=/published,readonly" --mount "type=bind,source=$repo/evals/rag/retrieval_experiments,target=/fixtures,readonly" --mount "type=bind,source=$repo/docs/evidence/rag-optimization/rag-e1plus-20261220,target=/history,readonly" --mount "type=bind,source=$repo/scripts/rag_e1_plus_regression.py,target=/regression.py,readonly" --mount "type=bind,source=$models,target=/models,readonly" --mount "type=bind,source=$exp,target=/exp,readonly" --mount "type=bind,source=$out,target=/out" --entrypoint python $image -B -u /exp/run.py $s
 if ($LASTEXITCODE -ne 0){throw "$s failed"}
}
