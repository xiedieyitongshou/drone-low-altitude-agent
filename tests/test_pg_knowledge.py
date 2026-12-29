"""Run integration checks only against an explicitly supplied empty disposable database."""
import os

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.db import session
from app.db.models import KnowledgeDocument, User
from app.schemas.advice import KnowledgeRetrievalRequest
from app.services import pg_knowledge as pg
from app.services.advice_retriever import retrieve_knowledge_by_request


def test_pg_opt_in(monkeypatch):
    monkeypatch.delenv("RAG_PG_INDEX_ENABLED", raising=False)
    assert not pg.enabled("高湿")
    monkeypatch.setenv("RAG_PG_INDEX_ENABLED", "1")
    monkeypatch.setenv("RAG_EF1B_ENABLED", "true")
    monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", "true")
    assert pg.enabled("高湿")
    assert not pg.enabled(" ")
    monkeypatch.setenv("RAG_EF1B_ENABLED", "false")
    assert not pg.enabled("高湿")


@pytest.mark.skipif(not os.getenv("RAG_PG_TEST_URL"), reason="needs disposable ParadeDB")
def test_pg_real_index(monkeypatch):
    engine = create_engine(os.environ["RAG_PG_TEST_URL"])
    assert engine.url.database == "rag_index_test"
    with session.SessionLocal() as source:
        docs = source.execute(select(KnowledgeDocument.__table__).where(
            KnowledgeDocument.visibility == "public", KnowledgeDocument.user_id.is_(None),
            KnowledgeDocument.review_status == "approved", KnowledgeDocument.is_active.is_(True)
        )).mappings().all()
    assert docs
    with engine.begin() as conn:
        if pg.backend() == "parade":
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
        User.__table__.create(conn)
        KnowledgeDocument.__table__.create(conn)
        conn.execute(KnowledgeDocument.__table__.insert(), [dict(d) for d in docs])
    factory = sessionmaker(engine)
    monkeypatch.setattr(session, "SessionLocal", factory)
    monkeypatch.setenv("RAG_EF1B_ENABLED", "true")
    monkeypatch.setenv("RAG_SINGLE_PASS_ENABLED", "true")
    monkeypatch.setenv("RAG_PG_INDEX_ENABLED", "1")
    with factory.begin() as db:
        stats = pg.rebuild(db)
    print(stats)
    assert stats["chunks"] >= stats["documents"] > 0 and stats["questions"] > 0
    if os.getenv("RAG_PG_COMPARE") == "1":
        from scripts.check_pg_knowledge import main

        main()
    query = "高湿环境下镜头结露怎么检查"
    hits = pg.PgRetriever().retrieve(query, top_k=10)
    first = hits[0]
    print(first.id, first.metadata["bm25_score"], first.metadata["embedding_score"])
    assert first.metadata["bm25_score"] > 0 and first.metadata["embedding_score"] > 0
    assert "高湿" in first.title
    response = retrieve_knowledge_by_request(KnowledgeRetrievalRequest(query=query, task_type="survey"))
    print(response.retrieval_status, [s.id for s in response.snippets])
    assert response.retrieval_metadata["index_version"] == stats["generation"]
    assert first.id in [s.id for s in response.snippets]
    with factory.begin() as db:
        db.execute(text("UPDATE knowledge_documents SET visibility='private' WHERE id=:id"),
                   dict(id=first.id))
    assert first.id not in [s.id for s in pg.PgRetriever().retrieve(query, top_k=50)]
    with factory.begin() as db:
        db.execute(text("UPDATE knowledge_documents SET visibility='public' WHERE id=:id"),
                   dict(id=first.id))
        stats = pg.rebuild(db)
    with factory() as db:
        pg.rebuild(db)
        db.rollback()
    assert pg.PgRetriever().retrieve(query, top_k=1)[0].metadata["index_version"] == stats["generation"]
    with factory.begin() as db:
        db.get(KnowledgeDocument, first.id).content += " revised"
    assert first.id not in [s.id for s in pg.PgRetriever().retrieve(query, top_k=50)]
    with factory.begin() as db:
        pg.rebuild(db)
    assert "revised" in pg.PgRetriever().retrieve(query, top_k=1)[0].content
