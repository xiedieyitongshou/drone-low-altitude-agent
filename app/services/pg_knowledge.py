"""Opt-in PostgreSQL index for single-pass E-F1-B. No DDL on application startup."""
import hashlib
import json
import os
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.schemas.advice import KnowledgeAdviceItem, KnowledgeAdviceLibrary, RetrievedKnowledgeSnippet
from app.services import knowledge_retrievers as hybrid, rag_bge, rag_ef1b
from app.services.bm25_knowledge_store import _tokenize_chunk, tokenize_text
from app.services.knowledge_chunker import build_indexed_chunks
from app.services.knowledge_reranker import rule_rerank_boost
from app.services.knowledge_runtime_control import document_allowed, read_control
from app.services.vector_knowledge_store import is_document_retrievable


def enabled(query):
    return bool(os.getenv("RAG_PG_INDEX_ENABLED") == "1" and (not query or query.strip())
                and rag_ef1b.enabled() and rag_ef1b.single_pass_enabled())


def backend():
    value = os.getenv("RAG_PG_BACKEND", "parade")
    if value not in {"native", "parade"}:
        raise ValueError("Invalid RAG_PG_BACKEND")
    return value


def schema(native):
    vector_type = "real[] CHECK (cardinality(embedding)=512)" if native else "vector(512)"
    terms = (
        """CREATE INDEX IF NOT EXISTS rag_terms ON rag_chunks USING gin
           (to_tsvector('simple', tokens))""" if native else
        """CREATE INDEX IF NOT EXISTS rag_terms ON rag_chunks USING bm25 (id, tokens)
           WITH (key_field='id')"""
    )
    return (
        f"""CREATE TABLE IF NOT EXISTS rag_chunks (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        chunk_id text UNIQUE NOT NULL, document_id text NOT NULL
            REFERENCES knowledge_documents(id) ON DELETE CASCADE,
        revision timestamp NOT NULL, source_xid xid NOT NULL, generation text NOT NULL, model text NOT NULL,
        content text NOT NULL, metadata jsonb NOT NULL, tokens text NOT NULL,
        embedding {vector_type} NOT NULL)""",
        terms,
        f"""CREATE TABLE IF NOT EXISTS rag_questions (
        chunk_id text REFERENCES rag_chunks(chunk_id) ON DELETE CASCADE,
        question text NOT NULL, embedding {vector_type} NOT NULL,
        PRIMARY KEY(chunk_id, question))""",
        """CREATE INDEX IF NOT EXISTS rag_document ON rag_chunks(document_id)""",
        """CREATE TABLE IF NOT EXISTS rag_retries (
            document_id text PRIMARY KEY REFERENCES knowledge_documents(id) ON DELETE CASCADE,
            source_xid xid NOT NULL, attempts int NOT NULL, retry_at timestamptz NOT NULL,
            error_type text NOT NULL)""",
    )


def _use_schema(db, native, *, create=False):
    # Fixed identifiers only. Keep the two experimental backends independent.
    namespace = "rag_native" if native else "rag_parade"
    if create:
        db.execute(text(f"CREATE SCHEMA IF NOT EXISTS {namespace}"))
    db.execute(text(f"SET LOCAL search_path TO {namespace}, public"))
    if db.scalar(text("SELECT current_schema()")) != namespace:
        raise RuntimeError("Missing PostgreSQL knowledge schema")


def read_library(db):
    from app.services.admin_knowledge_indexing import build_approved_active_library

    versions = {row.id: row for row in db.execute(text(
        "SELECT id, xmin AS xid, metadata_json FROM knowledge_documents"
    ))}
    revisions = {}
    library = build_approved_active_library(db=db, revisions=revisions)
    for i, item in enumerate(library.items):
        # File publications serialize the whole extra metadata object into notes.
        # Only actual prose belongs in the BGE input and question fingerprint.
        meta = versions[item.id].metadata_json or {}
        library.items[i] = _normalize_item(item, meta)
    return library, versions, revisions


def rebuild(db):
    """Run in a fresh transaction. Readers see the old or new generation, never a partial one."""
    db.execute(text("SET LOCAL lock_timeout = '3s'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('rag_chunks.rebuild'))"))
    native = backend() == "native"
    _use_schema(db, native, create=True)
    # Capture row versions before reading ORM values. Even direct SQL writes that
    # omit updated_at invalidate old chunks. A concurrent edit can only hide a hit.
    library, versions, revisions = read_library(db)
    return _publish(db, native, library, revisions,
                    {key: str(row.xid) for key, row in versions.items()})


class SourceChanged(Exception):
    """The source changed during encoding. Retry the newest revision next poll."""


def _publish(db, native, library, revisions, xids, *, document_id=None):
    cast = "CAST(:vec AS real[])" if native else "CAST(:vec AS vector)"
    chunks = build_indexed_chunks(library, merge_sop_notes=True)
    by_id = {item.id: item for item in library.items}
    generation = "pg-" + uuid4().hex
    provider = rag_bge.models() if chunks else None
    vectors = provider.encode_chunks(chunks) if chunks else []
    questions_by_id = {
        item.id: tuple(dict.fromkeys(item.spoken_questions or rag_ef1b.matching_questions(item)))
        for item in library.items
    }
    unique = tuple(dict.fromkeys(q for group in questions_by_id.values() for q in group))
    encoded = dict(zip(unique, provider.question_vectors(unique), strict=True)) if unique else {}
    # Take table locks only after the slow model work has finished.
    if document_id is None:
        for statement in schema(native):
            db.execute(text(statement))
        db.execute(text("DELETE FROM rag_chunks"))
        db.execute(text("DELETE FROM rag_retries"))
    else:
        current = db.scalar(text("""SELECT xmin::text FROM knowledge_documents
            WHERE id=:id FOR SHARE"""), {"id": document_id})
        if current != xids[document_id]:
            raise SourceChanged()
        db.execute(text("DELETE FROM rag_chunks WHERE document_id=:id"), {"id": document_id})
        db.execute(text("DELETE FROM rag_retries WHERE document_id=:id"), {"id": document_id})
    count = 0
    for chunk, vector in zip(chunks, vectors, strict=True):
        item = by_id[chunk.knowledge_id]
        db.execute(text(f"""INSERT INTO rag_chunks
            (chunk_id, document_id, revision, source_xid, generation, model, content, metadata, tokens, embedding)
            VALUES (:chunk, :doc, :rev, CAST(:xid AS xid), :gen, :model, :body, CAST(:meta AS jsonb), :tokens,
                    {cast})"""), dict(
            chunk=chunk.id, doc=item.id, rev=revisions[item.id], xid=xids[item.id], gen=generation,
            model=provider.model, body=chunk.content, meta=json.dumps(chunk.metadata),
            tokens=" ".join(_tokenize_chunk(chunk)), vec=vector if native else json.dumps(vector)))
        if chunk.chunk_index:
            continue
        for question in questions_by_id[item.id]:
            v = encoded[question]
            db.execute(text(f"""INSERT INTO rag_questions VALUES
                (:chunk, :question, {cast})"""),
                dict(chunk=chunk.id, question=question, vec=v if native else json.dumps(v)))
            count += 1
    return dict(generation=generation, documents=len(by_id), chunks=len(chunks), questions=count)


# Exact cosine search for this small corpus. Aggregate question matches before top-k.
PARADE_LEXICAL = """
    SELECT id, pdb.score(id) AS score FROM rag_chunks
    WHERE tokens ||| CAST(:terms AS text)
"""
NATIVE_LEXICAL = """
    SELECT id, ts_rank(to_tsvector('simple', tokens), q) AS score
    FROM rag_chunks CROSS JOIN to_tsquery('simple', :terms) q
    WHERE to_tsvector('simple', tokens) @@ q
"""


def search_sql(native, *, structured=False, spoken=False):
    # BGE outputs unit vectors. Native PostgreSQL is an exact small-corpus baseline.
    def similarity(alias):
        if native:
            return f"""(SELECT sum(a*b) FROM unnest({alias}.embedding, CAST(:vec AS real[])) v(a,b))"""
        return f"1 - ({alias}.embedding <=> CAST(:vec AS vector))"

    dense = similarity("c")
    join = extra = ""
    if spoken and not structured:
        join = f"""LEFT JOIN LATERAL (
            SELECT q.question, {similarity("q")} AS score
            FROM rag_questions q WHERE q.chunk_id=c.chunk_id
            ORDER BY score DESC NULLS LAST, q.question COLLATE "C" DESC LIMIT 1
        ) best ON true"""
        dense = f"greatest({dense}, best.score)"
        extra = "best.question AS matched_question,"
    elif not structured:
        dense = f"""greatest({dense}, (SELECT max({similarity("q")})
                    FROM rag_questions q WHERE q.chunk_id=c.chunk_id))"""
    return f"""
WITH lexical AS MATERIALIZED ({NATIVE_LEXICAL if native else PARADE_LEXICAL})
SELECT c.chunk_id, c.document_id, c.generation, c.content, c.metadata,
       d.title, d.source, d.source_url, l.score AS lexical,
       {extra} {dense} AS dense, {"to_jsonb(d)" if structured else "NULL"} AS document
FROM rag_chunks c JOIN knowledge_documents d
  ON d.id=c.document_id AND d.updated_at=c.revision AND d.xmin=c.source_xid
LEFT JOIN lexical l ON c.id=l.id
{join}
WHERE d.is_active AND d.review_status='approved' AND c.model=:model
  AND (d.effective_at IS NULL OR d.effective_at <= timezone('UTC',now()))
  AND (d.expires_at IS NULL OR d.expires_at >= timezone('UTC',now()))
"""


def version_for(versions):
    generations = sorted(set(versions.values()))
    return generations[0] if len(generations) == 1 else (
        "pg-set-" + hashlib.sha256(json.dumps(versions, sort_keys=True).encode()).hexdigest()[:24]
    )


class PgRetriever:
    name = "pg_hybrid"
    bm25_query = None
    version = None

    def __init__(self, *, structured=False):
        self.structured = structured
        self.matched_questions = {}
        self.library = None

    def retrieve(self, query, *, top_k, access_context=None, business_context=None):
        from app.db.session import SessionLocal

        provider = rag_bge.models()
        native = backend() == "native"
        spoken = not self.structured and os.getenv("RAG_RERANK_SPOKEN_ENABLED", "").strip().lower() in {"1", "true", "on", "yes"}
        self.matched_questions = {}
        tokens = tokenize_text(self.bm25_query or query)
        vector = provider.embed_texts([query])[0]
        params = dict(terms=(" | " if native else " ").join(dict.fromkeys(tokens)),
                      vec=vector if native else json.dumps(vector), model=provider.model)
        control = read_control()
        lexical, dense = [], []
        try:
            with SessionLocal() as db:
                _use_schema(db, native)
                sql = search_sql(native, structured=self.structured, spoken=spoken)
                rows = db.execute(text(sql), params).mappings().all()
        except SQLAlchemyError as exc:
            raise RuntimeError("PostgreSQL knowledge index unavailable") from exc
        documents = {}
        self.document_versions = {r.document_id: r.generation for r in rows}
        self.version = version_for(self.document_versions)
        for row in rows:
            if not document_allowed(row.document_id, access_context, control, row.generation, indexed_row=True):
                continue
            if self.structured:
                documents[row.document_id] = row.document
            if not is_document_retrievable(row.metadata, access_context, business_context,
                                           document_id=row.chunk_id):
                continue
            if spoken and row.matched_question:
                self.matched_questions[row.chunk_id] = row.matched_question
            boost = rule_rerank_boost(row.metadata, business_context)
            for pool, score in ((lexical, row.lexical), (dense, row.dense)):
                if score is None or score < 0 or (pool is lexical and score == 0):
                    continue
                pool.append(RetrievedKnowledgeSnippet(
                    id=row.document_id, title=row.title, content=row.content,
                    source=row.source, source_url=row.source_url, score=round(score*(1+boost*.05), 6),
                    metadata={**row.metadata, "index_version": row.generation, "rerank_boost": boost,
                              "lexical_backend": "ts_rank" if native else "pg_search"}))
        if self.structured:
            # Advice and snippets must see exactly the same MVCC snapshot.
            self.library = KnowledgeAdviceLibrary(
                version=self.version or "empty", items=[_advice_item(d) for d in documents.values()])
        for pool in (lexical, dense):
            pool.sort(key=lambda s: (-s.score, -s.metadata["rerank_boost"], s.title, s.metadata["chunk_id"]))
        return hybrid._merge_hybrid_results(
            bm25_results=lexical[:3*top_k], embedding_results=dense[:3*top_k],
            top_k=top_k, business_context=business_context,
            bm25_weight=hybrid.HYBRID_BM25_WEIGHT, embedding_weight=hybrid.HYBRID_EMBEDDING_WEIGHT,
            metadata_weight=hybrid.HYBRID_METADATA_WEIGHT)


def _advice_item(document):
    from app.db.models import KnowledgeDocument
    from app.services.admin_knowledge_indexing import _document_to_advice_item
    from datetime import datetime

    for key in ("effective_at", "expires_at"):
        if document[key]:
            document[key] = datetime.fromisoformat(document[key])
    item = _document_to_advice_item(KnowledgeDocument(**document))
    return _normalize_item(item, document["metadata_json"] or {})


def _normalize_item(item, meta):
    return KnowledgeAdviceItem.model_validate({
        **item.model_dump(), "notes": meta.get("notes"),
        "priority": meta.get("priority") or item.priority, "action_type": meta.get("action_type"),
    })
