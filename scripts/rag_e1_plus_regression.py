"""Docker-only regression against the frozen retrieval experiments, without monkeypatching services."""

import argparse
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
from time import perf_counter

FROZEN = Path("/fixtures")
HISTORY = Path("/history")
OUTPUT = Path("/out")
FLAG = "RAG_E1_PLUS_ENABLED"


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(name, obj):
    with (OUTPUT / name).open("x", encoding="utf8") as stream:
        json.dump(obj, stream, ensure_ascii=False, indent=2)


def signature(response):
    # Only the per-publication UUID differs between two freshly created index generations.
    data = response.model_dump(mode="json")
    data["retrieval_metadata"].pop("index_version", None)
    for item in data["snippets"]:
        item["metadata"].pop("index_version", None)
    for item in data["advice"]:
        item.pop("index_version", None)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def describe(item):
    meta = item.metadata
    return dict(
        id=item.id,
        chunk=meta["chunk_id"],
        score=item.score,
        via=meta.get("retrievers", [meta["retriever"]]),
        **{
            k: meta[k]
            for k in ("bm25_score", "embedding_score", "metadata_boost", "relevance_method")
            if k in meta
        },
    )


def setup(suite):
    from app.schemas.advice import KnowledgeRetrievalRequest
    from app.services import knowledge_index_versions as versions

    meta = read(HISTORY / f"{suite}-runtime.json")
    source = Path("/published/advice_rules.json")
    published = versions.current_snapshot(Path("/published/index"))
    assert published.version == meta["source_version"]
    assert digest(published.source) == digest(source) == meta["corpus_sha256"]
    inputs = FROZEN / (
        "rag-bcde-20261220/frozen.json" if suite == "original" else "rag-e1-20261220/numeric.json"
    )
    assert digest(inputs) == meta["cases_sha256"]
    cases = read(inputs)
    library = read(source)
    if suite == "numeric":
        docs = FROZEN / "rag-e1-20261220/extra-docs.json"
        assert digest(docs) == read(docs.with_name("provenance.json"))["docs"]
        library["items"].extend(read(docs))
    target = Path("data/knowledge/advice_rules.json")
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(library, ensure_ascii=False, indent=2), encoding="utf8")
    snapshot = versions.ensure_default_snapshot()
    versions.validate_bundle(snapshot)
    assert digest(snapshot.directory / "bm25_documents.json") == meta["chunk_sha256"]
    assert len(library["items"]) == meta["documents"]
    assert len(cases) == (100 if suite == "original" else 48)
    history = json.loads(gzip.decompress((HISTORY / f"{suite}-cases.json.gz").read_bytes()))
    old = {r["id"]: r for r in history if r["mode"] == "E1+"}
    assert len(old) == len(cases)
    requests = {c["id"]: KnowledgeRetrievalRequest.model_validate(c["payload"]) for c in cases}
    return meta, cases, old, requests, snapshot


def run(suite, mode, rounds):
    from app.services import advice_retriever as service
    from app.services import knowledge_index_versions as versions
    from app.services.knowledge_reranker import is_llm_enabled

    assert not is_llm_enabled() and os.environ["KNOWLEDGE_RETRIEVER"] == "bm25"
    assert not os.environ.get(FLAG)
    meta, cases, old, requests, snapshot = setup(suite)
    if mode == "reference":
        for name, expected in meta["sources"].items():
            assert digest(Path(service.__file__).parent / (name + ".py")) == expected, name
    else:
        for folder, key in (("embedding", "files"), ("reranker", "reranker_files")):
            for name, expected in meta[key].items():
                assert digest(Path("/models") / folder / name) == expected, name
        assert digest(Path(service.__file__).with_name("rag_aliases.json")) == meta["dictionary_sha256"]
    print(suite, mode, len(cases), "requests, snapshot", snapshot.version, flush=True)
    failures = []
    rows = {}
    reference = {} if mode == "reference" else read(OUTPUT / f"{suite}-reference.json")
    variants = ["reference"] if mode == "reference" else ["unset", "off", "on"]
    for variant in variants:
        if variant in {"on", "off"}:
            os.environ[FLAG] = "true" if variant == "on" else "false"
        if variant == "on":
            # Match the archived Docker run, including CPU reduction order at six decimals.
            # Keep these process-wide PyTorch settings out of the API process.
            import torch

            torch.set_num_threads(meta["threads"])
            torch.set_num_interop_threads(1)
        for c in cases:
            key = c["id"]
            prev = old[key]
            response = service.retrieve_knowledge_by_request(requests[key])
            m = response.retrieval_metadata
            if response.retrieval_status not in ("success", "rewritten_success", "fallback"):
                raise RuntimeError(
                    (
                        variant,
                        key,
                        response.retrieval_status,
                        m.get("reason_code"),
                        m.get("stage"),
                        m.get("error_type"),
                    )
                )
            assert m["index_version"] == snapshot.version
            sig = signature(response)
            if variant == "reference":
                reference[key] = sig
                continue
            if variant in {"off", "unset"}:
                assert m["retriever"] == "bm25" and "pipeline" not in m
                if sig != reference[key]:
                    failures.append([key, variant, "default_changed"])
                if variant == "off":
                    rows[key] = {"off": [x.metadata["chunk_id"] for x in response.snippets]}
                continue
            assert m["pipeline"] == "e1_plus" and m["retriever"] == "hybrid"
            assert all(x["llm_review_status"] in {"disabled", "not_needed"} for x in m["attempts"])
            evidence = m.get("evidence_check", {})
            actual = [describe(item) for item in response.snippets]
            for item in response.snippets:
                if "embedding_score" in item.metadata and item.metadata.get("embedding_provider"):
                    assert item.metadata["embedding_provider"] == "transformers-cpu"
            expected = "fallback" if prev["gate_decision"] == "insufficient" else prev["status"]
            route = "business" if not c["payload"].get("query") else "rules"
            if "rerank_pool" in m:
                route = "supplement" + (f"_{m['rerank_pool']}" if m["rerank_pool"] else "")
            checks = {
                "returned": actual == prev["returned"],
                "status": response.retrieval_status == expected,
                "reason": (m["reason_code"] == "accepted") == bool(actual),
                "success": (response.retrieval_status in {"success", "rewritten_success"}) == bool(actual),
                "attempts": [a["query"] for a in m["attempts"]] == [a["query"] for a in prev["attempts"]],
                "route": route == prev["route"],
                "gate": evidence.get("decision", "unchanged") == prev["gate_decision"],
                "removed": evidence.get("removed", []) == prev["removed"],
                "advice": [a.id for a in response.advice] == prev["advice_ids"],
                "fallback": (m["reason_code"] == "insufficient_numeric_evidence")
                == (prev["gate_decision"] == "insufficient"),
            }
            for name, ok in checks.items():
                if not ok:
                    failures.append([key, variant, name])
                    if name == "returned":
                        print("Expected", prev["returned"], "received", actual, flush=True)
            rows[key].update(
                on=[x["chunk"] for x in actual],
                signature=sig,
                status=response.retrieval_status,
                route=route,
                reason=m["reason_code"],
                details=actual,
                checks=checks,
                evidence=evidence,
                expected=c["expected"],
                gold=c.get("evidence", []),
                business=route == "business",
                ms=[],
            )
        print(variant, "mismatches", len(failures), failures[:6], flush=True)
    if mode == "reference":
        save(f"{suite}-reference.json", reference)
        return
    save(f"{suite}-warm.json", {"rows": rows, "failures": failures})
    for turn in range(rounds):
        for c in cases:
            key = c["id"]
            start = perf_counter()
            response = service.retrieve_knowledge_by_request(requests[key])
            elapsed = (perf_counter() - start) * 1000
            if signature(response) != rows[key]["signature"]:
                failures.append([key, "on", f"repeat_{turn + 1}"])
            rows[key]["ms"].append(round(elapsed, 5))
        print("timed round", turn + 1, "mismatches", len(failures), flush=True)
    assert versions.current_snapshot(snapshot.root).version == snapshot.version
    versions.validate_bundle(snapshot)
    model = service.rag_bge.models()
    assert len(model._vectors) == meta["chunks"] and all(
        len(v) == 512 and math.isclose(sum(x * x for x in v), 1, abs_tol=1e-5) for v in model._vectors
    )
    save(
        f"{suite}-result.json",
        {
            "rows": rows,
            "failures": failures,
            "rounds": rounds,
            "version": meta["source_version"],
            "model": model.model,
            "ranker": meta["reranker"],
            "providers": model.ranker.get_providers(),
            "threads": model.torch.get_num_threads(),
            "interop_threads": model.torch.get_num_interop_threads(),
            "chunks": len(model._vectors),
            "sources": {
                p.name: digest(p)
                for p in Path(service.__file__).parent.glob("*.py")
                if p.stem.startswith("rag_") or p.stem in meta["sources"]
            },
        },
    )
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("suite", choices=["original", "numeric"])
    parser.add_argument("mode", choices=["reference", "regression"])
    parser.add_argument("--rounds", type=int, choices=range(1, 7), default=3)
    args = parser.parse_args()
    assert __debug__ and Path.cwd() == Path("/tmp") and Path("/.dockerenv").exists()
    run(args.suite, args.mode, args.rounds)
