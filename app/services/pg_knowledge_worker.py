"""Reconcile PostgreSQL knowledge rows with their published chunks, one document per transaction."""
import asyncio
import logging
import os
from datetime import datetime

from sqlalchemy import text

from app.schemas.advice import KnowledgeAdviceLibrary
from app.services import pg_knowledge as pg

logger = logging.getLogger(__name__)

# The committed source rows themselves form a durable work list. Intermediate edits
# coalesce and transaction rollbacks require no queue cleanup. Never clear the
# independent file publisher's index_dirty bit.
PENDING = """
WITH source AS (
    SELECT d.id, d.xmin::text AS revision, d.updated_at,
           (d.is_active AND d.review_status='approved'
            AND (d.effective_at IS NULL OR d.effective_at <= timezone('UTC',now()))
            AND (d.expires_at IS NULL OR d.expires_at >= timezone('UTC',now()))) AS eligible
    FROM knowledge_documents d
)
SELECT s.*, to_jsonb(doc) AS document, coalesce(r.attempts, 0) AS failures
FROM source s JOIN knowledge_documents doc ON doc.id=s.id
LEFT JOIN rag_retries r ON r.document_id=s.id AND r.source_xid=doc.xmin
WHERE (r.retry_at IS NULL OR r.retry_at <= now())
  AND CASE WHEN s.eligible THEN NOT EXISTS (
       SELECT 1 FROM rag_chunks c WHERE c.document_id=s.id AND c.source_xid=doc.xmin
         AND c.revision=s.updated_at AND c.model=:model)
      ELSE EXISTS (SELECT 1 FROM rag_chunks c WHERE c.document_id=s.id)
        OR EXISTS (SELECT 1 FROM rag_retries f WHERE f.document_id=s.id)
      END
ORDER BY s.eligible, s.updated_at, s.id LIMIT 1
"""


def initialize(db):
    """Explicit migration for both empty and already-built indexes."""
    native = pg.backend() == "native"
    db.execute(text("SET LOCAL lock_timeout = '3s'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('rag_chunks.rebuild'))"))
    pg._use_schema(db, native, create=True)
    for statement in pg.schema(native):
        db.execute(text(statement))


def process_one(factory):
    native = pg.backend() == "native"
    with factory.begin() as db:
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext('rag_chunks.rebuild'))")):
            return "busy"
        pg._use_schema(db, native)
        db.execute(text("SET LOCAL lock_timeout = '3s'"))
        row = db.execute(text(PENDING), {"model": pg.rag_bge.LocalBge.model}).mappings().first()
        if not row:
            return "idle"
        from app.db.models import KnowledgeIndexJob
        started = datetime.utcnow()
        try:
            with db.begin_nested():
                library = KnowledgeAdviceLibrary(version="incremental", items=(
                    [pg._advice_item(row.document)] if row.eligible else []))
                stats = pg._publish(db, native, library, {row.id: row.updated_at},
                            {row.id: row.revision}, document_id=row.id)
        except pg.SourceChanged:
            return "superseded"
        except Exception as exc:
            # Roll back the entire document (including questions) before
            # recording failure. A newer source revision skips this backoff.
            attempts = row.failures + 1
            db.execute(text("""
                INSERT INTO rag_retries(document_id, source_xid, attempts, retry_at, error_type)
                SELECT id, xmin, :attempts, now() + make_interval(secs => :delay), :error
                FROM knowledge_documents WHERE id=:id AND xmin::text=:revision
                ON CONFLICT(document_id) DO UPDATE SET source_xid=excluded.source_xid,
                    attempts=excluded.attempts, retry_at=excluded.retry_at, error_type=excluded.error_type
            """), dict(id=row.id, revision=row.revision, attempts=attempts,
                       delay=min(300, 2 ** min(attempts, 9)), error=type(exc).__name__))
            logger.warning("PG knowledge retry scheduled: %s, attempt %s", type(exc).__name__, attempts)
            db.add(KnowledgeIndexJob(status="failed", index_type="pg_incremental",
                publication_phase="failed", document_count=1, error_message=type(exc).__name__,
                started_at=started, finished_at=datetime.utcnow()))
            return "retry"
        db.add(KnowledgeIndexJob(status="success", index_type="pg_incremental" if row.eligible else "pg_withdraw",
            publication_phase="completed", document_count=1, chunk_count=stats["chunks"],
            index_version=stats["generation"], started_at=started, finished_at=datetime.utcnow()))
        return "published" if row.eligible else "withdrawn"


async def run(factory, interval=2):
    while True:
        try:
            result = await asyncio.to_thread(process_one, factory)
        except Exception as exc:
            logger.error("PG knowledge worker unavailable: %s", type(exc).__name__)
            result = "unavailable"
        await asyncio.sleep(0 if result in {"published", "withdrawn", "retry"} else interval)


def enabled():
    return os.getenv("RAG_PG_AUTO_INDEX") == "1"
