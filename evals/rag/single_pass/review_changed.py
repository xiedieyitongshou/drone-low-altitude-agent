"""Explicit paid step. Send only changed, nonempty inputs from the 200 frozen cases."""
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import local

import httpx

from app.schemas.advice import RetrievedKnowledgeSnippet
from app.services import llm_client, rag_llm_review

OUT = Path("/out")
USAGE = local()
SEND = httpx.Client.send


def track(client, request, **kwargs):
    if str(request.url) != "https://api.deepseek.com/chat/completions":
        raise RuntimeError("Unexpected provider")
    response = SEND(client, request, **kwargs)
    USAGE.status = response.status_code
    if response.is_success:
        data = response.json()
        USAGE.tokens = data["usage"]["total_tokens"]
        USAGE.model = data["model"]
    return response


def run(task):
    case_id, digest, (question, pairs) = task
    items = [RetrievedKnowledgeSnippet(id=key, title="", content=body, score=1) for key, body in pairs]
    USAGE.status, USAGE.tokens, USAGE.model = None, 0, None
    start = time.perf_counter()
    selected, verdict = rag_llm_review.review(question, items)
    return dict(id=case_id, digest=digest, final=[s.id for s in selected], verdict=verdict,
                ms=round((time.perf_counter() - start) * 1000, 2), tokens=USAGE.tokens,
                model=USAGE.model, status=USAGE.status)


def main(suite):
    assert suite in {"original", "numeric"} and sys.argv[2:] == ["--paid-changed-only"]
    config = llm_client.load_llm_config()
    assert llm_client.is_llm_enabled() and config.provider == "deepseek" and config.model == "deepseek-v4-flash"
    old = json.loads(Path("/history.json").read_bytes())
    cases = {c["id"]: c for c in json.loads(Path("evals/rag/llm_review/frozen.json").read_bytes())
             if c["suite"] == suite}
    assert len(old) == 200
    rows = [json.loads(line) for line in (OUT / (suite + ".jsonl")).read_bytes().splitlines()]
    by_id = {(r["id"], r["on"]): r for r in rows}
    assert len(rows) == len(by_id) == 2 * len(cases)
    inputs = dict(map(json.loads, (OUT / (suite + ".inputs")).read_bytes().splitlines()))
    jobs = []
    for i, c in cases.items():
        before, after = by_id[i, False], by_id[i, True]
        assert before["review_input"] == old[i]
        if not after["local"] or after["review_input"] == old[i]:
            continue
        payload = inputs[i]
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
        assert digest == after["review_input"] and payload[0] == c["payload"]["query"]
        assert [key for key, _ in payload[1]] == after["local"]
        jobs.append((i, digest, payload))
    print(suite, "changed requests", len(jobs), flush=True)
    httpx.Client.send = track
    with (OUT / (suite + ".reviews")).open("x") as file, ThreadPoolExecutor(max_workers=2) as pool:
        for row in pool.map(run, jobs):
            print(json.dumps(row), file=file, flush=True)
            print(row["id"], row["status"], row["verdict"], row["tokens"], flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
