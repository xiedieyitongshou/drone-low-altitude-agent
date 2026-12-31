"""One-time, insert-only S7 seed. Never refresh documents from disk at startup."""
import os
from pathlib import Path

from sqlalchemy import select, text

from app.db.models import KnowledgeDocument
from app.services import pg_knowledge
from scripts.import_knowledge_json import _load_and_validate_payload, _map_item_to_document_values

ROOT = Path(__file__).resolve().parents[1]
SOURCES = (
    ("data/knowledge/advice_rules.json", 17),
    ("evals/rag/documents/library.json", 4),
    ("evals/rag/cn250/reduced.json", 42),
    ("evals/rag/cn250/library.json", 156),
)


def documents():
    items = {}
    for name, count in SOURCES:
        payload = _load_and_validate_payload(ROOT / name)
        if len(payload.items) != count:
            raise ValueError(f"Unexpected S7 source size: {name}")
        for item in payload.items:
            values = _map_item_to_document_values(item.model_dump(mode="json"), library_version=payload.version)
            if item.id in items or values["visibility"] != "public" or values["tenant_id"] != "public":
                raise ValueError(f"Invalid public S7 seed: {item.id}")
            items[item.id] = values
    return items


def install(db):
    if not pg_knowledge.enabled(None) or pg_knowledge.backend() != "parade" or os.getenv("RAG_POLICY_ARTICLES_V2") != "1":
        raise RuntimeError("Use the PostgreSQL S7 Compose override")
    items = documents()
    db.execute(text("SET LOCAL lock_timeout = '3s'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('rag_chunks.rebuild'))"))
    existing = set(db.scalars(select(KnowledgeDocument.id)))
    missing = items.keys() - existing
    if not missing:
        return {"created": 0, "preserved": len(items), "publication": "unchanged"}
    db.add_all(KnowledgeDocument(**v) for k,v in items.items() if k in missing)
    db.flush()
    result = pg_knowledge.rebuild(db)
    if existing <= set(list(items)[:SOURCES[0][1]]):
        if (result["documents"],result["chunks"],result["questions"]) != (219,8081,85):
            raise RuntimeError(f"S7 baseline mismatch, rollback: {result}")
    published = set(db.scalars(text("SELECT DISTINCT document_id FROM rag_parade.rag_chunks")))
    if not missing <= published:
        raise RuntimeError("Some new S7 documents did not publish")
    return dict(created=len(missing), preserved=len(items)-len(missing), **result)
