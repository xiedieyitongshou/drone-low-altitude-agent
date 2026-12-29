import json
import os
import pickle
import time
from dataclasses import dataclass
from pathlib import Path

from app.schemas.advice import (
    KnowledgeAccessContext,
    KnowledgeAdviceLibrary,
    KnowledgeBusinessContext,
    RetrievedKnowledgeSnippet,
)
from app.services.embedding_providers import (
    EmbeddingProvider,
    MockEmbeddingProvider,
    cosine_similarity,
    provider_metadata,
)
from app.services.knowledge_chunker import IndexedKnowledgeChunk, build_indexed_chunks
from app.services.knowledge_reranker import rule_rerank_boost
from app.services.vector_knowledge_store import (
    DEFAULT_INDEX_DIR,
    get_default_knowledge_path,
    is_document_retrievable,
)


DEFAULT_EMBEDDING_MIN_SCORE = 0.25


@dataclass
class EmbeddingIndex:
    embeddings: list[list[float]]
    metadata: dict[str, object]


class LocalEmbeddingKnowledgeStore:
    """Local embedding index with provider metadata validation."""

    index_kind = "embedding"

    def __init__(
        self,
        *,
        provider: EmbeddingProvider | None = None,
        knowledge_path: Path | None = None,
        index_dir: Path | None = None,
        min_score: float | None = None,
    ) -> None:
        self._default_location = provider is None and knowledge_path is None and index_dir is None
        self._snapshot = None
        self.provider = provider or MockEmbeddingProvider()
        self.knowledge_path = knowledge_path or get_default_knowledge_path()
        self.index_dir = index_dir or DEFAULT_INDEX_DIR
        self.index_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.index_dir / "embedding_index.pkl"
        self.documents_path = self.index_dir / "embedding_documents.json"
        self.metadata_path = self.index_dir / "embedding_metadata.json"
        self.min_score = min_score if min_score is not None else _load_min_score()

    def build_index(self) -> int:
        from app.services.knowledge_index_versions import store_snapshot

        store = store_snapshot(self, force=True)
        return len(build_indexed_chunks(store._load_library()))

    def _build_index(self) -> int:
        library = self._load_library()
        chunks = build_indexed_chunks(library)
        embeddings = self.provider.embed_texts([_embedding_chunk_text(chunk) for chunk in chunks])
        metadata = self._expected_metadata()
        index = EmbeddingIndex(embeddings=embeddings, metadata=metadata)

        with self.index_path.open("wb") as file:
            pickle.dump(index, file)
        self.documents_path.write_text(
            json.dumps([chunk.__dict__ for chunk in chunks], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        return len(chunks)

    def retrieve(
        self,
        query_text: str,
        *,
        top_k: int = 5,
        access_context: KnowledgeAccessContext | None = None,
        business_context: KnowledgeBusinessContext | None = None,
    ) -> list[RetrievedKnowledgeSnippet]:
        from app.services.knowledge_index_versions import store_snapshot
        from app.services.knowledge_runtime_control import filter_runtime_results, store_retrieval_paused

        if store_retrieval_paused(self):
            return []
        store = store_snapshot(self)
        results = store._retrieve(query_text, top_k=top_k, access_context=access_context, business_context=business_context)
        results = [item.model_copy(update={"metadata": {**item.metadata, "index_version": store._snapshot.version}}) for item in results]
        return filter_runtime_results(results, access_context, root=store._snapshot.root)

    def _retrieve(self, query_text, *, top_k=5, access_context=None, business_context=None):
        from app.services.knowledge_runtime_control import document_allowed, read_control

        control = read_control(self._snapshot.root)
        chunks = self._read_documents()
        vectors = self._document_vectors(chunks)
        if len(chunks) != len(vectors):
            raise ValueError("Embedding index/document count mismatch")
        query_embedding = self._query_vector(query_text)
        if not query_embedding:
            return []

        scored_chunks: list[tuple[float, float, IndexedKnowledgeChunk]] = []
        for chunk, embedding in zip(chunks, vectors, strict=True):
            if not document_allowed(chunk.knowledge_id, access_context, control, self._snapshot.version):
                continue
            if not is_document_retrievable(chunk.metadata, access_context, business_context, document_id=chunk.id):
                continue

            score = self._similarity(query_embedding, embedding, chunk)
            if score < self.min_score:
                continue
            rerank_boost = rule_rerank_boost(chunk.metadata, business_context)
            scored_chunks.append((score * (1 + rerank_boost * 0.05), rerank_boost, chunk))

        scored_chunks.sort(key=lambda item: (-item[0], -item[1], item[2].title))
        retriever_metadata = {
            "retriever": "embedding",
            "embedding_provider": self.provider.name,
            "embedding_model": self.provider.model,
            "embedding_dimension": self.provider.dimension,
            "min_score": self.min_score,
        }
        return [
            RetrievedKnowledgeSnippet(
                id=chunk.knowledge_id,
                title=chunk.title,
                content=chunk.content,
                score=round(score, 6),
                source=chunk.source,
                source_url=chunk.source_url,
                metadata={**chunk.metadata, **retriever_metadata, "rerank_boost": round(rerank_boost, 6)},
            )
            for score, rerank_boost, chunk in scored_chunks[:top_k]
        ]

    def _similarity(self, query, embedding, chunk: IndexedKnowledgeChunk) -> float:
        return cosine_similarity(query, embedding)

    def _query_vector(self, query_text: str) -> list[float]:
        return self.provider.embed_texts([query_text])[0]

    def _read_documents(self):
        self._ensure_index()
        chunks = [
            IndexedKnowledgeChunk(**item)
            for item in json.loads(self.documents_path.read_text(encoding="utf-8-sig"))
        ]
        return chunks

    def _ensure_index(self) -> None:
        if not self.index_path.exists() or not self.documents_path.exists() or not self.metadata_path.exists():
            raise RuntimeError("知识索引版本不完整，请重新发布。")

    def _document_vectors(self, chunks: list[IndexedKnowledgeChunk]) -> list[list[float]]:
        return self._load_index().embeddings

    def _load_index(self) -> EmbeddingIndex:
        with self.index_path.open("rb") as file:
            return pickle.load(file)

    def _load_library(self) -> KnowledgeAdviceLibrary:
        payload = json.loads(self.knowledge_path.read_text(encoding="utf-8-sig"))
        return KnowledgeAdviceLibrary.model_validate(payload)

    def _expected_metadata(self) -> dict[str, object]:
        return {
            **provider_metadata(self.provider),
            "knowledge_path": str(self.knowledge_path),
            "knowledge_mtime": self.knowledge_path.stat().st_mtime if self.knowledge_path.exists() else None,
            "created_at": int(time.time()),
        }

def _embedding_chunk_text(chunk: IndexedKnowledgeChunk) -> str:
    keywords = [
        str(value) for key in ("keywords", "topic_tags", "spoken_questions")
        if isinstance(values := chunk.metadata.get(key), list) for value in values
    ]
    keyword_text = " ".join(keywords)
    return f"{chunk.title}\n{chunk.content}\n{keyword_text}"


def _load_min_score() -> float:
    raw_value = os.getenv("KNOWLEDGE_EMBEDDING_MIN_SCORE")
    if raw_value is None:
        return DEFAULT_EMBEDDING_MIN_SCORE
    try:
        return float(raw_value)
    except ValueError:
        return DEFAULT_EMBEDDING_MIN_SCORE
