"""Sequential ASGI requests, real DeepSeek, no fabricated answers."""
import csv
import json
import logging
import os
import secrets
import time
import httpx
from fastapi.testclient import TestClient
from app.services import rag_llm_review


def run(root,out,snapshot):
    if os.getenv("NL_PARSER_MODE") == "hybrid":
        os.environ.update(NL_PARSER_STRATEGY="semantic_v2",KNOWLEDGE_CONTEXT_ENABLED="true",
                          AGENT_REQUEST_TIMEOUT_MS="45000",KNOWLEDGE_RETRIEVER="bm25")
        import torch
        torch.set_num_threads(2)
    from main import app
    logging.disable(logging.WARNING)
    live = TestClient(app,raise_server_exceptions=False)
    original = httpx.Client.send
    review = rag_llm_review.review
    with (root/"cn250/adapted/labels.csv").open(encoding="utf-8-sig") as f:
        labels = list(csv.DictReader(f))
    frozen = json.loads((root/"retrieval_experiments/rag-bcde-20261220/frozen.json").read_bytes())
    payloads = {"expanded-"+r["id"]:r["payload"] for r in frozen}
    for r in labels:
        key = r["id"]
        payloads.setdefault(key,dict(task_type="cruise",query=r["question"],top_k=3))
        assert (payloads[key].get("query") or "") == r["question"]
    assert len(payloads)==250
    def track(client,request,**kwargs):
        if request.url.host=="testserver":
            return original(client,request,**kwargs)
        if str(request.url)!="https://api.deepseek.com/chat/completions":
            raise httpx.ConnectError("Only DeepSeek is enabled for this run",request=request)
        call={}
        rec["calls"].append(call)
        start=time.perf_counter()
        try:
            response=original(client,request,**kwargs)
            call["code"]=response.status_code
            if response.is_success:
                data=response.json()
                call.update(model=data.get("model"),usage=data.get("usage",{}))
            return response
        finally:
            call["ms"]=round((time.perf_counter()-start)*1000,2)
    def measured(query,snippets):
        rec["local"]=[s.metadata["chunk_id"] for s in snippets]
        start=time.perf_counter()
        selected,decision=review(query,snippets)
        rec.update(verdict=decision,review_ms=round((time.perf_counter()-start)*1000,2))
        return selected,decision

    def execute(key,agent=False):
        nonlocal rec
        rec=dict(id=key,calls=[],review_ms=0,verdict="skipped")
        payload=payloads[key]
        path="/agent/query" if agent else "/knowledge/advice/retrieve"
        start=time.perf_counter()
        response=live.post(path,json={"query":payload["query"]} if agent else payload)
        rec.update(ms=round((time.perf_counter()-start)*1000,2),http=response.status_code)
        body=response.json() if response.is_success else {}
        if agent:
            rec.update({k:body.get(k) for k in ("intent","message","success","parser_source","target_endpoint")})
            rec["composed"]=bool(body.get("composed"))
            rec["runtime"]=(body.get("agent_runtime") or {}).get("status")
            body=body.get("result") or {}
            rec["result_keys"]=list(body)
            def find_retrieval(obj):
                if isinstance(obj,dict):
                    if "retrieval_status" in obj:
                        return obj
                    obj=list(obj.values())
                if isinstance(obj,list):
                    for v in obj:
                        found=find_retrieval(v)
                        if found:
                            return found
            body=find_retrieval(body) or {}
        meta=body.get("retrieval_metadata") or {}
        rec.update(status=body.get("retrieval_status"),reason=meta.get("reason_code"),
                   backend=meta.get("retriever"),final=[x["metadata"]["chunk_id"] for x in body.get("snippets",[])],
                   advice=len(body.get("advice",[])))
        rec.setdefault("local",rec["final"])
        return rec

    rec={}
    httpx.Client.send=track
    rag_llm_review.review=measured
    try:
        snapshot("start")
        for agent,keys in [(False,list(payloads)),(True,["expanded-SZ1","doc-0","s7-001","s7-009","s7-012",
            "s7-020","s7-030","s7-036","s7-043","s7-047","expanded-NA1","doc-43"])]:
            if not agent and os.environ.get("AGENT_ONLY")=="1":
                continue
            name="agent" if agent else "api"
            path=out/(name+".jsonl")
            if agent:
                creds=dict(username="s7-"+secrets.token_hex(5),password=secrets.token_hex(16))
                assert live.post("/auth/register",json=creds).status_code==201
                token=live.post("/auth/login",json=creds).json()["access_token"]
                live.headers["Authorization"]="Bearer "+token
            done={json.loads(l)["id"] for l in path.read_bytes().splitlines()} if path.exists() else set()
            for i,key in enumerate(keys,1):
                if key in done:
                    continue
                result=execute(key,agent)
                with path.open("a",encoding="utf8") as f:
                    print(json.dumps(result,ensure_ascii=False),file=f)
                if i%25==0 or i==1 or agent:
                    print(name,i,key,result["http"],result["status"],result["verdict"])
                assert result["http"]==200
                if not agent:
                    assert result["backend"]=="pg_hybrid"
                if i%50==0:
                    snapshot(name+str(i))
    finally:
        httpx.Client.send=original
        rag_llm_review.review=review
        live.close()
