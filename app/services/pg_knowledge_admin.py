"""Admin projection for automatic PostgreSQL publishing. Leave file dirty flags intact."""
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.db.models import KnowledgeIndexJob
from app.services import pg_knowledge as pg, pg_knowledge_worker as worker


def active():
    return worker.enabled() and pg.enabled(None)


def states(db, document_id=None):
    pg._use_schema(db, pg.backend() == "native")
    query = """
        SELECT d.id, c.generation, r.attempts,
            CASE WHEN NOT d.is_active THEN 'withdrawn'
                 WHEN d.review_status <> 'approved' THEN 'unapproved'
                 WHEN d.expires_at < timezone('UTC',now()) THEN 'expired'
                 WHEN d.effective_at > timezone('UTC',now()) THEN 'scheduled'
                 WHEN c.generation IS NOT NULL THEN 'published'
                 WHEN r.attempts IS NOT NULL THEN 'retrying'
                 ELSE 'pending' END AS state
        FROM public.knowledge_documents d
        LEFT JOIN rag_chunks c ON c.document_id=d.id AND c.source_xid=d.xmin
          AND c.revision=d.updated_at AND c.model=:model
        LEFT JOIN rag_retries r ON r.document_id=d.id AND r.source_xid=d.xmin
    """
    params = {"model": pg.rag_bge.LocalBge.model}
    if document_id is not None:
        query += " WHERE d.id=:id"
        params["id"] = document_id
    return {r.id: r for r in db.execute(text(query), params)}


def project(response, row):
    response.index_status = row.state if row else "pending"
    response.index_dirty = response.index_status in {"pending", "retrying"}
    response.index_attempts = (row.attempts or 0) if row else 0
    return response


def retry(db, document_id):
    pg._use_schema(db, pg.backend() == "native")
    ready = db.scalar(text("""
        UPDATE rag_retries r SET retry_at=now() FROM public.knowledge_documents d
        WHERE r.document_id=:id AND d.id=r.document_id AND d.xmin=r.source_xid
        RETURNING r.document_id
    """), {"id": document_id})
    db.commit()
    return bool(ready)


def current_access(document_id, generation, access_context):
    """A file withdrawal can only be superseded by a verified, current PG revision."""
    from app.db.session import SessionLocal
    from app.services.vector_knowledge_store import is_document_visible

    try:
        with SessionLocal() as db:
            pg._use_schema(db, pg.backend() == "native")
            metadata = db.scalar(text("""
                SELECT c.metadata FROM rag_chunks c JOIN public.knowledge_documents d
                  ON d.id=c.document_id AND d.xmin=c.source_xid AND d.updated_at=c.revision
                WHERE d.id=:id AND c.generation=:generation AND c.model=:model
                  AND d.is_active AND d.review_status='approved'
                  AND (d.effective_at IS NULL OR d.effective_at <= timezone('UTC',now()))
                  AND (d.expires_at IS NULL OR d.expires_at >= timezone('UTC',now()))
                LIMIT 1
            """), dict(id=document_id, generation=generation, model=pg.rag_bge.LocalBge.model))
            return metadata is not None and is_document_visible(metadata, access_context)
    except (SQLAlchemyError, RuntimeError):
        return False


def rebuild(db, actor):
    from app.services.admin_knowledge_indexing import to_index_job_response

    started = datetime.utcnow()
    try:
        with db.begin_nested():
            stats = pg.rebuild(db)
        job = KnowledgeIndexJob(status="success", publication_phase="completed",
            index_version=stats["generation"], document_count=stats["documents"], chunk_count=stats["chunks"])
    except Exception as exc:
        job = KnowledgeIndexJob(status="failed", publication_phase="failed", error_message=type(exc).__name__)
    job.index_type = "pg_full"
    job.triggered_by_user_id = actor
    job.started_at, job.finished_at = started, datetime.utcnow()
    db.add(job)
    db.commit()
    db.refresh(job)
    return to_index_job_response(job)
