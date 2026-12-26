"""Opt-in query normalization, two-pass relevance recovery and numeric evidence checks."""

import json
import os
import re
from functools import lru_cache
from pathlib import Path

from app.schemas.advice import KnowledgeAccessContext, RetrievedKnowledgeSnippet
from app.services import rag_bge, rag_evidence
from app.services.knowledge_reranker import INDEX_LABELS, required_identifiers
from app.services.knowledge_runtime_control import filter_runtime_results

CUTOFF = 0.50


def enabled() -> bool:
    return os.getenv("RAG_E1_PLUS_ENABLED", "").strip().lower() in {"true", "1", "yes", "on"}


@lru_cache(maxsize=1)
def _aliases() -> tuple[re.Pattern, dict[str, str]]:
    data = json.loads(Path(__file__).with_name("rag_aliases.json").read_text(encoding="utf-8"))
    aliases = {word: term for term, variants in data.items() for word in variants}
    return re.compile("|".join(re.escape(w) for w in sorted(aliases, key=len, reverse=True))), aliases


def normalize(query: str) -> str:
    pattern, aliases = _aliases()
    return pattern.sub(lambda match: aliases[match.group()], query)


def supplement(
    query: str,
    pools: list[list[RetrievedKnowledgeSnippet]],
    access: KnowledgeAccessContext | None,
    *, score_candidates=None,
) -> tuple[list[RetrievedKnowledgeSnippet], int | None]:
    """Only the first two failed lexical pools participate. Reuse scores within this request."""
    required = required_identifiers(query)
    scores: dict[tuple[str, str], float] = {}
    for round_no, pool in enumerate(pools, 1):
        eligible = []
        pairs = []
        for item in filter_runtime_results(pool, access):
            body = INDEX_LABELS.sub("", item.title + "\n" + item.content).lower()
            if not all(token in body for token in required):
                continue
            eligible.append(item)
            pairs.append((query, INDEX_LABELS.sub("", item.content).strip()))
        if not pairs:
            continue
        if score_candidates is None:
            unseen = list(dict.fromkeys(p for p in pairs if p not in scores))
            if unseen:
                scores.update(zip(unseen, rag_bge.models().rerank(unseen), strict=True))
            values = [scores[pair] for pair in pairs]
        else:
            # Two documents may have identical body text but different associated questions.
            values = score_candidates(pairs, eligible)
        best = max(range(len(pairs)), key=values.__getitem__)
        score = values[best]
        if score >= CUTOFF:
            item = eligible[best]
            return [
                item.model_copy(
                    update={
                        "metadata": {
                            **item.metadata,
                            "relevance_method": "bge_onnx",
                            "rerank_score": score,
                            "rerank_pool": round_no,
                        }
                    }
                )
            ], round_no
    return [], None


def check_evidence(
    original: str,
    snippets: list[RetrievedKnowledgeSnippet],
) -> tuple[list[RetrievedKnowledgeSnippet], dict]:
    # Check the original query, not aliases or terms added during retry. Do not backfill.
    needs = rag_evidence.requirements(original)
    kept, removed = [], []
    for item in snippets:
        reason = rag_evidence.missing(item.content, needs) if needs else None
        if reason:
            removed.append({"chunk": item.metadata.get("chunk_id") or item.id, "missing": reason})
        else:
            kept.append(item)
    return kept, {
        "requirements": [need.label() for need in needs],
        "removed": removed,
        "decision": "insufficient" if removed and not kept else "pruned" if removed else "unchanged",
    }
