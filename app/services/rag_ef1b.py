"""E-F1-B uses an in-memory view of one published generation, never a second publication."""
import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path

from app.schemas.advice import KnowledgeAdviceLibrary
from app.services import rag_bge, rag_evidence
from app.services.bm25_knowledge_store import LocalBm25KnowledgeStore
from app.services.embedding_providers import cosine_similarity
from app.services.knowledge_chunker import build_indexed_chunks
from app.services.knowledge_index_versions import bind_store, selected_default_snapshot
from app.services.knowledge_retrievers import HybridKnowledgeRetriever


def enabled() -> bool:
    return os.getenv("RAG_EF1B_ENABLED", "").strip().lower() in {"true", "1", "yes", "on"}


def question_recall_enabled() -> bool:
    return os.getenv("RAG_QUESTION_RECALL_ENABLED", "").strip().lower() in {"true", "1", "yes", "on"}


def single_pass_enabled() -> bool:
    return os.getenv("RAG_SINGLE_PASS_ENABLED", "true").strip().lower() in {"true", "1", "yes", "on"}


def rerank_bodies(query, snippets, *, matched_questions=None):
    """Score each fused chunk once. Stable ties preserve hybrid ordering."""
    pairs = []
    for snippet in snippets:
        body = rag_evidence.passage_body(snippet.content).strip()
        # Question variants are ranking hints only, never evidence.
        hint = (matched_questions or {}).get(snippet.metadata.get("chunk_id"))
        pairs.append((query, f"{hint}\n{body}" if hint and body else body))
    if not pairs:
        return []
    scores = rag_bge.models().rerank(pairs)
    ranked = [
        s.model_copy(update={
            "score": score,
            "metadata": {**s.metadata, "hybrid_score": s.score, "rerank_score": score,
                         "relevance_method": "bge_onnx"},
        })
        for s, score, (_, body) in zip(snippets, scores, pairs, strict=True) if body
    ]
    return sorted(ranked, key=lambda s: -s.score)


@lru_cache(maxsize=1)
def _questions():
    return json.loads(Path(__file__).with_name("rag_ef1b_questions.json").read_bytes())


def matching_questions(item):
    entry = _questions().get(item.id + "::chunk-1")
    if entry:
        text = json.dumps([item.title, item.advice_text, item.notes], ensure_ascii=False)
        if hashlib.sha256(text.encode()).hexdigest() == entry["sha256"]:
            return entry["questions"]
    return []


@lru_cache(maxsize=2)
def _view(source: Path):
    library = KnowledgeAdviceLibrary.model_validate_json(source.read_bytes())
    chunks = build_indexed_chunks(library, merge_sop_notes=True)
    questions = {item.id + "::chunk-1": matching_questions(item) for item in library.items}
    return chunks, LocalBm25KnowledgeStore.index_chunks(chunks), questions


class _MergedBm25(LocalBm25KnowledgeStore):
    def _read_documents(self):
        self._ensure_index()
        chunks, index, _ = _view(self._snapshot.source)
        return index, chunks


class _MergedEmbedding(rag_bge.SnapshotBgeStore):
    # A new store is created per request. A retry must not replace the first query.
    first_vector = None
    question_recall = False
    _question_index = None

    def _question_vectors(self):
        if self._question_index is None:
            allowed = _view(self._snapshot.source)[2]
            flat = tuple(dict.fromkeys(q for questions in allowed.values() for q in questions))
            vectors = self.provider.question_vectors(flat) if flat else []
            lookup = dict(zip(flat, vectors, strict=True))
            self._question_index = {
                key: [(q, lookup[q]) for q in dict.fromkeys(questions)]
                for key, questions in allowed.items() if questions
            }
        return self._question_index

    def _similarity(self, query, embedding, chunk):
        # Called only after visibility and applicability checks. Reduce before top-k:
        # a question is a search key, never a standalone result or evidence.
        score = super()._similarity(query, embedding, chunk)
        if self.question_recall:
            for _, vector in self._question_vectors().get(chunk.id, ()):
                score = max(score, cosine_similarity(query, vector))
        return score

    def _read_documents(self):
        self._ensure_index()
        return _view(self._snapshot.source)[0]

    def _document_vectors(self, chunks):
        # Separate cache identity even when E1+ uses the same published directory.
        return self.provider.documents(self._snapshot.directory / "ef1b", chunks)

    def _query_vector(self, query_text):
        vector = super()._query_vector(query_text)
        if self.first_vector is None:
            self.first_vector = vector
        return vector

    def score_candidates(self, pairs, items):
        vectors = self._question_vectors()
        scores = []
        if not hasattr(self, "_scores"):
            self._scores = {}
        for (query, body), item in zip(pairs, items, strict=True):
            key = (query, body, item.metadata.get("chunk_id"))
            if key in self._scores:
                scores.append(self._scores[key])
                continue
            score = self.provider.rerank([(query, body)])[0]
            options = vectors.get(item.metadata.get("chunk_id"))
            if options:
                _, best = max((cosine_similarity(self.first_vector, v), q) for q, v in options)
                score = (score + self.provider.rerank([(query, best)])[0]) / 2
            self._scores[key] = score
            scores.append(score)
        return scores


def create_retriever(*, question_recall: bool = False) -> HybridKnowledgeRetriever:
    snapshot = selected_default_snapshot()
    store = _MergedEmbedding(provider=rag_bge.models(), min_score=0.0)
    store.question_recall = question_recall
    return HybridKnowledgeRetriever(
        bm25_store=bind_store(_MergedBm25(), snapshot),
        embedding_store=bind_store(store, snapshot),
    )
