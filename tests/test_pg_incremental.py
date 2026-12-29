"""Disposable Docker database only. Exercise real pg_search, pgvector and BGE."""
import os
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text


@pytest.mark.skipif(os.getenv("PG_INCREMENTAL_TEST") != "1", reason="requires isolated ParadeDB")
def test_incremental(monkeypatch):
    from app.db.models import KnowledgeDocument
    from app.db.session import SessionLocal, engine
    from app.services import pg_knowledge as pg, pg_knowledge_worker as worker
    from scripts.import_knowledge_json import import_knowledge_json
    from main import app

    assert engine.url.database == "rag_index_test" and engine.url.host.startswith("rag-test-")
    assert worker.enabled() and pg.backend() == "parade"
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT to_regclass('public.knowledge_documents')")) is None
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    import_knowledge_json()
    with SessionLocal.begin() as db:
        worker.initialize(db)

    def execute(sql):
        with engine.begin() as conn:
            return conn.execute(text(sql))

    def tick():
        return worker.process_one(SessionLocal)

    def originals():
        return execute("""SELECT id, chunk_id, generation, xmin::text FROM rag_parade.rag_chunks
            WHERE document_id!='inc' ORDER BY id""").all()

    def state():
        return execute("""SELECT c.content, c.generation, c.source_xid=d.xmin
            FROM rag_parade.rag_chunks c JOIN knowledge_documents d ON c.document_id=d.id
            WHERE d.id='inc'""").first()

    def wait_for(predicate):
        deadline = monotonic() + 15
        while monotonic() < deadline:
            if predicate():
                return
            sleep(.15)
        pytest.fail(f"worker timeout, state={state()}")

    def hits():
        return [s for s in pg.PgRetriever().retrieve("测试高湿镜头检查", top_k=30) if s.id == "inc"]

    assert not originals()
    with TestClient(app):
        wait_for(lambda: len(originals()) == 17)
    assert execute("SELECT count(*) FROM rag_parade.rag_questions").scalar() == 85
    with SessionLocal.begin() as db:
        worker.initialize(db)
    initial = originals()
    assert len({r.generation for r in initial}) == 17
    print("empty index bootstrapped 17 chunks and 85 questions", flush=True)
    assert tick() == "idle"
    with SessionLocal.begin() as db:
        db.add(KnowledgeDocument(id="inc", title="测试高湿镜头检查", content="初版", knowledge_type="sop",
            task_types_json=["all"], metadata_json={"spoken_questions": ["测试高湿镜头检查"]}))
    assert tick() == "idle" and not state()
    with TestClient(app):
        started = monotonic()
        execute("UPDATE knowledge_documents SET review_status='approved' WHERE id='inc'")
        wait_for(lambda: state() and state()[2])
        print("auto insert seconds", round(monotonic()-started, 2), flush=True)
        assert hits() and execute("SELECT count(*) FROM rag_parade.rag_questions").scalar() == 86
        started = monotonic()
        execute("UPDATE knowledge_documents SET content='自动更新' WHERE id='inc'")
        wait_for(lambda: state() and '自动更新' in state()[0])
        print("auto update seconds", round(monotonic()-started, 2), flush=True)
        assert '自动更新' in hits()[0].content
    assert originals() == initial
    execute("UPDATE knowledge_documents SET content=E'步骤1：检查镜头\\n步骤2：核对电池' WHERE id='inc'")
    assert tick() == "published"
    assert len(hits()) == 2
    execute("""UPDATE knowledge_documents SET content='合并后的单步检查',
               metadata_json='{"spoken_questions":["新问句"]}' WHERE id='inc'""")
    assert tick() == "published"
    assert len(hits()) == 1
    assert execute("""SELECT question FROM rag_parade.rag_questions
                      WHERE chunk_id LIKE 'inc::%'""").scalars().all() == ["新问句"]
    assert tick() == "idle"
    with engine.connect() as conn:
        conn.execute(text("UPDATE knowledge_documents SET content='回滚' WHERE id='inc'"))
        conn.rollback()
    assert tick() == "idle"
    execute("UPDATE knowledge_documents SET content='并发一' WHERE id='inc'")
    assert not hits()
    model = pg.rag_bge.models()
    encode = model.encode_chunks

    def race(chunks):
        assert len(chunks) == 1 and chunks[0].knowledge_id == "inc"
        assert tick() == "busy"
        execute("UPDATE knowledge_documents SET content='并发二' WHERE id='inc'")
        return encode(chunks)

    with monkeypatch.context() as patch:
        patch.setattr(model, "encode_chunks", race)
        assert tick() == "superseded"
    assert not hits()
    assert tick() == "published" and "并发二" in state()[0]
    before = state()
    execute("UPDATE knowledge_documents SET content='失败后恢复' WHERE id='inc'")
    publish = pg._publish

    def fault(*args, **kwargs):
        publish(*args, **kwargs)
        raise RuntimeError("failure after inserts")

    with monkeypatch.context() as patch:
        patch.setattr(pg, "_publish", fault)
        assert tick() == "retry"
    assert state()[:2] == before[:2] and not hits()
    assert execute("SELECT attempts FROM rag_parade.rag_retries").scalar() == 1
    assert tick() == "idle"
    with TestClient(app):
        wait_for(lambda: "失败后恢复" in state()[0])
    assert not execute("SELECT count(*) FROM rag_parade.rag_retries").scalar()
    execute("UPDATE knowledge_documents SET is_active=false WHERE id='inc'")
    assert tick() == "withdrawn" and state() is None
    assert execute("SELECT count(*) FROM rag_parade.rag_questions").scalar() == 85
    execute("""UPDATE knowledge_documents SET is_active=true,
        effective_at=timezone('UTC',now())+interval '1 second',
        expires_at=timezone('UTC',now())+interval '6 seconds' WHERE id='inc'""")
    assert tick() == "idle"
    with TestClient(app):
        wait_for(lambda: state() is not None)
        wait_for(lambda: state() is None)
    execute("UPDATE knowledge_documents SET expires_at=NULL WHERE id='inc'")
    assert tick() == "published"
    execute("DELETE FROM knowledge_documents WHERE id='inc'")
    assert state() is None and tick() == "idle"
    assert originals() == initial
    print("unchanged original chunks", len(initial), flush=True)
