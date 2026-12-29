"""Read-only smoke comparison for stored questions. This is not an independent evaluation."""
from collections import Counter

from sqlalchemy import text

from app.db import session
from app.schemas.advice import KnowledgeBusinessContext
from app.services import pg_knowledge, rag_ef1b
from app.services.vector_knowledge_store import _LEGACY_SEED_SCENES


def context(metadata):
    scene = _LEGACY_SEED_SCENES.get(metadata["knowledge_id"], ["knowledge"])[0]
    return KnowledgeBusinessContext(
        scene=scene, risk_tags=metadata.get("risk_type") or [],
        overall_decision=(metadata.get("decision_scope") or ["allow"])[0]
        if scene in ("recommend", "compare") else None,
        province=metadata.get("province"), city=metadata.get("city"), region=metadata.get("region"),
    )


def main():
    with session.SessionLocal() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        pg_knowledge._use_schema(db, pg_knowledge.backend() == "native")
        rows = db.execute(text("""
            SELECT q.question, c.chunk_id, c.metadata
            FROM rag_questions q JOIN rag_chunks c USING (chunk_id)
            JOIN knowledge_documents d ON c.document_id=d.id AND c.source_xid=d.xmin
            WHERE d.visibility='public' AND d.is_active AND d.review_status='approved'
            ORDER BY c.chunk_id, q.question
        """)).all()
    if not rows:
        raise RuntimeError("No public question bindings to check")
    for label, retriever in [("file", rag_ef1b.create_retriever(question_recall=True)),
                             ("postgres", pg_knowledge.PgRetriever())]:
        for with_context in (False, True):
            counts = Counter()
            for question, target, metadata in rows:
                hits = retriever.retrieve(question, top_k=5,
                                          business_context=context(metadata) if with_context else None)
                ranks = [s.metadata["chunk_id"] for s in hits]
                counts["top1"] += int(target in ranks[:1])
                counts["top5"] += int(target in ranks)
            print(label, "binding context" if with_context else "no context", len(rows), dict(counts))


if __name__ == "__main__":
    main()
