"""Optional CPU-only BGE models. Never rebuild or replace a published index."""

import math
import os
from functools import lru_cache
from pathlib import Path
from threading import RLock

from app.services.bm25_knowledge_store import LocalBm25KnowledgeStore
from app.services.embedding_knowledge_store import (
    LocalEmbeddingKnowledgeStore,
    _embedding_chunk_text,
)
from app.services.knowledge_chunker import IndexedKnowledgeChunk
from app.services.knowledge_index_versions import bind_store, selected_default_snapshot
from app.services.knowledge_retrievers import HybridKnowledgeRetriever

QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
BATCH = 8
_LOCK = RLock()


class BgeUnavailable(RuntimeError):
    """The selected local model pair cannot provide reliable results."""


class LocalBge:
    name = "transformers-cpu"
    model = "BAAI/bge-small-zh-v1.5"
    dimension = 512

    def __init__(self, root: Path):
        # Imports are optional for the standard API image.
        import onnxruntime as ort
        import torch
        from transformers import AutoModel, AutoTokenizer

        self.torch = torch
        encoder, ranker = root / "embedding", root / "reranker"
        offline = {"local_files_only": True, "trust_remote_code": False}
        self.tokenizer = AutoTokenizer.from_pretrained(encoder, **offline)
        self.encoder = AutoModel.from_pretrained(encoder, use_safetensors=True, **offline).cpu().eval()
        if self.encoder.config.hidden_size != self.dimension:
            raise ValueError("Unexpected BGE encoder dimension")
        self.pair_tokenizer = AutoTokenizer.from_pretrained(ranker, use_fast=False, **offline)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.ranker = ort.InferenceSession(
            str(ranker / "onnx/model_quantized.onnx"), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self.input_names = {i.name for i in self.ranker.get_inputs()}
        self._snapshot_dir: Path | None = None
        self._vectors: list[list[float]] = []

    def _encode(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        with _LOCK, self.torch.inference_mode():
            for offset in range(0, len(texts), BATCH):
                inputs = self.tokenizer(
                    texts[offset : offset + BATCH],
                    padding=True,
                    truncation=True,
                    max_length=512,
                    return_tensors="pt",
                )
                cls = self.encoder(**inputs).last_hidden_state[:, 0]
                norm = self.torch.nn.functional.normalize(cls, p=2, dim=1)
                if not self.torch.isfinite(norm).all():
                    raise ValueError("Nonfinite embedding")
                vectors.extend(norm.tolist())
        return vectors

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        try:
            return self._encode([QUERY_PREFIX + text for text in texts])
        except Exception as exc:
            raise BgeUnavailable("query_embedding") from exc

    def encode_chunks(self, chunks: list[IndexedKnowledgeChunk]) -> list[list[float]]:
        return self._encode([_embedding_chunk_text(c) for c in chunks])

    def documents(self, directory: Path, chunks: list[IndexedKnowledgeChunk]) -> list[list[float]]:
        # One immutable snapshot at a time. Keep the previous cache intact if encoding fails.
        with _LOCK:
            if self._snapshot_dir != directory:
                try:
                    vectors = self.encode_chunks(chunks)
                except Exception as exc:
                    raise BgeUnavailable("document_embedding") from exc
                self._snapshot_dir, self._vectors = directory, vectors
            return self._vectors

    @lru_cache(maxsize=1)
    def question_vectors(self, questions: tuple[str, ...]) -> list[list[float]]:
        try:
            return self._encode(list(questions))
        except Exception as exc:
            raise BgeUnavailable("question_embedding") from exc

    def rerank(self, pairs: list[tuple[str, str]]) -> list[float]:
        scores = []
        try:
            with _LOCK:
                for offset in range(0, len(pairs), BATCH):
                    batch = pairs[offset : offset + BATCH]
                    tokens = self.pair_tokenizer(
                        [q for q, _ in batch],
                        [p for _, p in batch],
                        padding=True,
                        truncation=True,
                        max_length=512,
                        return_tensors="np",
                    )
                    inputs = {name: tokens[name] for name in self.input_names}
                    logits = self.ranker.run(None, inputs)[0].reshape(-1)
                    if len(logits) != len(batch) or not all(math.isfinite(x) for x in logits):
                        raise ValueError("Invalid reranker output")
                    scores.extend(1 / (1 + math.exp(-max(-80, min(80, float(x))))) for x in logits)
        except Exception as exc:
            raise BgeUnavailable("reranking") from exc
        return scores


@lru_cache(maxsize=1)
def _load(root: Path) -> LocalBge:
    try:
        if (
            not (root / "embedding/model.safetensors").is_file()
            or not (root / "reranker/onnx/model_quantized.onnx").is_file()
        ):
            raise FileNotFoundError("Missing local model files")
        return LocalBge(root)
    except Exception as exc:
        # Tokenizers and native inference libraries use different exception hierarchies.
        raise BgeUnavailable("model_load") from exc


def models() -> LocalBge:
    with _LOCK:
        return _load(Path(os.getenv("RAG_BGE_MODEL_DIR", "/models")).resolve())


class SnapshotBgeStore(LocalEmbeddingKnowledgeStore):
    def _document_vectors(self, chunks: list[IndexedKnowledgeChunk]) -> list[list[float]]:
        # Published vectors may be mock embeddings. Only reuse the pinned, validated chunk text.
        return self.provider.documents(self._snapshot.directory, chunks)


def create_bge_retriever() -> HybridKnowledgeRetriever:
    snapshot = selected_default_snapshot()
    return HybridKnowledgeRetriever(
        bm25_store=bind_store(LocalBm25KnowledgeStore(), snapshot),
        embedding_store=bind_store(SnapshotBgeStore(provider=models(), min_score=0.0), snapshot),
    )
