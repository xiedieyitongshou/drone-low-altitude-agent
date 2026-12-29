import json
import math
import pickle
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from app.schemas.advice import (
    KnowledgeAccessContext,
    KnowledgeAdviceLibrary,
    KnowledgeBusinessContext,
    RetrievedKnowledgeSnippet,
)
from app.services.vector_knowledge_store import (
    DEFAULT_INDEX_DIR,
    get_default_knowledge_path,
    is_document_retrievable,
)
from app.services.knowledge_chunker import IndexedKnowledgeChunk, build_indexed_chunks
from app.services.knowledge_reranker import rule_rerank_boost


BM25_K1 = 1.5
BM25_B = 0.75
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


@dataclass
class Bm25Index:
    doc_tokens: list[list[str]]
    doc_term_freqs: list[dict[str, int]]
    doc_lengths: list[int]
    avg_doc_length: float
    idf: dict[str, float]


class LocalBm25KnowledgeStore:
    """Lightweight BM25 index for keyword-oriented knowledge retrieval."""

    index_kind = "bm25"

    def __init__(self, *, knowledge_path: Path | None = None, index_dir: Path | None = None) -> None:
        self._default_location = knowledge_path is None and index_dir is None
        self._snapshot = None
        self.knowledge_path = knowledge_path or get_default_knowledge_path()
        self.index_dir = index_dir or DEFAULT_INDEX_DIR
        self.index_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.index_dir / "bm25_index.pkl"
        self.documents_path = self.index_dir / "bm25_documents.json"

    def build_index(self) -> int:
        from app.services.knowledge_index_versions import store_snapshot

        store = store_snapshot(self, force=True)
        return len(build_indexed_chunks(store._load_library()))

    def _build_index(self) -> int:
        library = self._load_library()
        chunks = build_indexed_chunks(library)
        index = self.index_chunks(chunks)
        with self.index_path.open("wb") as file:
            pickle.dump(index, file)
        self.documents_path.write_text(
            json.dumps([chunk.__dict__ for chunk in chunks], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return len(chunks)

    @staticmethod
    def index_chunks(chunks: list[IndexedKnowledgeChunk]) -> Bm25Index:
        doc_tokens = [_tokenize_chunk(chunk) for chunk in chunks]
        doc_term_freqs = [dict(Counter(tokens)) for tokens in doc_tokens]
        doc_lengths = [len(tokens) for tokens in doc_tokens]
        avg_doc_length = sum(doc_lengths) / len(doc_lengths) if doc_lengths else 0.0
        document_frequency = _document_frequency(doc_tokens)
        idf = {
            term: math.log(1 + (len(chunks) - frequency + 0.5) / (frequency + 0.5))
            for term, frequency in document_frequency.items()
        }
        return Bm25Index(
            doc_tokens=doc_tokens,
            doc_term_freqs=doc_term_freqs,
            doc_lengths=doc_lengths,
            avg_doc_length=avg_doc_length,
            idf=idf,
        )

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
        index, chunks = self._read_documents()
        if len(chunks) != len(index.doc_term_freqs) or len(chunks) != len(index.doc_lengths):
            raise ValueError("BM25 index/document count mismatch")
        query_tokens = tokenize_text(query_text)
        if not query_tokens:
            return []

        scored_chunks: list[tuple[float, float, IndexedKnowledgeChunk]] = []
        for chunk_index, chunk in enumerate(chunks):
            if not document_allowed(chunk.knowledge_id, access_context, control, self._snapshot.version):
                continue
            if not is_document_retrievable(chunk.metadata, access_context, business_context, document_id=chunk.id):
                continue

            score = _bm25_score(
                query_tokens=query_tokens,
                term_freqs=index.doc_term_freqs[chunk_index],
                doc_length=index.doc_lengths[chunk_index],
                avg_doc_length=index.avg_doc_length,
                idf=index.idf,
            )
            if score <= 0:
                continue
            rerank_boost = rule_rerank_boost(chunk.metadata, business_context)
            scored_chunks.append((score * (1 + rerank_boost * 0.05), rerank_boost, chunk))

        scored_chunks.sort(key=lambda item: (-item[0], -item[1], item[2].title))
        return [
            RetrievedKnowledgeSnippet(
                id=chunk.knowledge_id,
                title=chunk.title,
                content=chunk.content,
                score=round(score, 6),
                source=chunk.source,
                source_url=chunk.source_url,
                metadata={**chunk.metadata, "retriever": "bm25", "rerank_boost": round(rerank_boost, 6)},
            )
            for score, rerank_boost, chunk in scored_chunks[:top_k]
        ]

    def _read_documents(self):
        self._ensure_index()
        index = self._load_index()
        chunks = [
            IndexedKnowledgeChunk(**item)
            for item in json.loads(self.documents_path.read_text(encoding="utf-8-sig"))
        ]
        return index, chunks

    def _ensure_index(self) -> None:
        if not self.index_path.exists() or not self.documents_path.exists():
            raise RuntimeError("知识索引版本不完整，请重新发布。")

    def _load_index(self) -> Bm25Index:
        with self.index_path.open("rb") as file:
            return pickle.load(file)

    def _load_library(self) -> KnowledgeAdviceLibrary:
        payload = json.loads(self.knowledge_path.read_text(encoding="utf-8-sig"))
        return KnowledgeAdviceLibrary.model_validate(payload)


def tokenize_text(text: str) -> list[str]:
    raw_tokens = [match.group(0).lower() for match in TOKEN_PATTERN.finditer(text)]
    tokens: list[str] = []
    chinese_buffer: list[str] = []

    def flush_chinese_buffer() -> None:
        if not chinese_buffer:
            return
        tokens.extend(chinese_buffer)
        if len(chinese_buffer) >= 2:
            tokens.extend("".join(chinese_buffer[index : index + 2]) for index in range(len(chinese_buffer) - 1))
        if len(chinese_buffer) >= 3:
            tokens.extend("".join(chinese_buffer[index : index + 3]) for index in range(len(chinese_buffer) - 2))
        chinese_buffer.clear()

    for token in raw_tokens:
        if _is_chinese_char(token):
            chinese_buffer.append(token)
            continue
        flush_chinese_buffer()
        tokens.append(token)

    flush_chinese_buffer()
    return tokens


def _tokenize_chunk(chunk: IndexedKnowledgeChunk) -> list[str]:
    keywords = [
        str(value) for key in ("keywords", "topic_tags", "spoken_questions")
        if isinstance(values := chunk.metadata.get(key), list) for value in values
    ]
    keyword_text = " ".join(keywords)
    return tokenize_text(f"{chunk.title}\n{chunk.content}\n{keyword_text}")


def _document_frequency(doc_tokens: list[list[str]]) -> dict[str, int]:
    frequencies: Counter[str] = Counter()
    for tokens in doc_tokens:
        frequencies.update(set(tokens))
    return dict(frequencies)


def _bm25_score(
    *,
    query_tokens: list[str],
    term_freqs: dict[str, int],
    doc_length: int,
    avg_doc_length: float,
    idf: dict[str, float],
) -> float:
    if doc_length <= 0 or avg_doc_length <= 0:
        return 0.0

    score = 0.0
    for term in set(query_tokens):
        term_frequency = term_freqs.get(term, 0)
        if term_frequency <= 0:
            continue
        denominator = term_frequency + BM25_K1 * (1 - BM25_B + BM25_B * doc_length / avg_doc_length)
        score += idf.get(term, 0.0) * term_frequency * (BM25_K1 + 1) / denominator
    return score


def _is_chinese_char(value: str) -> bool:
    return len(value) == 1 and "\u4e00" <= value <= "\u9fff"
