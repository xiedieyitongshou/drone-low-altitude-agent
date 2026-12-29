"""Disposable PostgreSQL 16 + BGE. No access to a live admin database."""
import os
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text


@pytest.mark.skipif(os.getenv("PG_ADMIN_TEST") != "1", reason="isolated Docker only")
def test_admin_publishing(monkeypatch):
    from app.db.session import engine, SessionLocal
    from app.services import pg_knowledge as pg, knowledge_index_versions
    from scripts.import_knowledge_json import import_knowledge_json
    from main import app

    assert engine.url.database == "rag_index_test" and engine.url.host.startswith("rag-test-")
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT to_regclass('public.knowledge_documents')")) is None
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    import_knowledge_json()
    with SessionLocal.begin() as db:
        print(pg.rebuild(db), flush=True)
    root = "/admin/knowledge"
    title = "高湿镜头结露专项检查"
    query = {"task_type": "survey", "query": title}

    def forbid(*args, **kwargs):
        pytest.fail("file index selected")

    monkeypatch.setattr(knowledge_index_versions, "pin_default_snapshot", forbid)
    with TestClient(app) as client:
        credentials = dict(username="admin_smoke", password=uuid4().hex)
        assert client.post("/auth/register", json=credentials).status_code == 201
        token = client.post("/auth/login", json=credentials).json()["access_token"]
        headers = {"Authorization": "Bearer " + token}
        assert client.get(root, headers=headers).status_code == 403
        with engine.begin() as conn:
            owner = conn.scalar(text("UPDATE users SET role='admin' WHERE username='admin_smoke' RETURNING id"))

        def api(method="GET", path="", payload=None):
            res = client.request(method, root + path, headers=headers, json=payload)
            assert res.status_code in (200, 201), res.text
            return res.json()

        def search():
            data = client.post("/knowledge/advice/retrieve", json=query).json()
            assert data["retrieval_status"] != "error", data
            if data["retrieval_status"] != "maintenance":
                assert data["retrieval_metadata"]["retriever"] == "pg_hybrid"
            return [s for s in data["snippets"] if s["id"] == doc["id"]]

        def wait(state):
            deadline = monotonic() + 15
            while monotonic() < deadline:
                current = api(path=path)
                if current["index_status"] == state:
                    print(state, current["index_dirty"], current["index_attempts"], flush=True)
                    return current
                sleep(.15)
            pytest.fail(str(current))

        def status(**values):
            return api("POST", path + "/status", values)

        control = "/retrieval-control"
        assert api(path=control)["automatic_index"]
        doc = api("POST", "", dict(title=title, content=title+"，检查设备和镜头。", knowledge_type="sop",
            task_types=["survey"], metadata={"spoken_questions": [title]}))
        path = "/" + doc["id"]
        assert doc["index_status"] == "unapproved" and not search()
        status(review_status="approved")
        assert not wait("published")["index_dirty"]
        assert search()
        def fail(*args, **kwargs):
            raise RuntimeError("injected failure")
        with monkeypatch.context() as patch:
            patch.setattr(pg, "_publish", fail)
            api("PATCH", path, {"content": title+"，更新后检查电池。"})
            assert wait("retrying")["index_dirty"] and not search()
            assert api(path=control)["retry_count"] == 1
            assert api(path="?index_dirty=true")["total"] == 1
            with engine.begin() as conn:
                assert conn.execute(text(
                    "UPDATE rag_parade.rag_retries SET retry_at=now()+interval '60 seconds'"
                )).rowcount == 1
        api("POST", path + "/retry")
        wait("published")
        assert client.post(root+path+"/retry", headers=headers).status_code == 409
        assert "更新后" in search()[0]["content"]
        assert api(path="?index_dirty=true")["total"] == 0
        status(review_status="rejected")
        wait("unapproved")
        assert not search()
        status(review_status="approved")
        wait("published")
        assert search()
        status(is_active=False)
        assert not search()
        wait("withdrawn")
        status(is_active=True)
        wait("published")
        assert search()
        api("PATCH", path, {"visibility": "private", "user_id": owner})
        wait("published")
        assert not search()
        api("PATCH", path, {"visibility": "public", "user_id": None})
        wait("published")
        assert search()
        api("PUT", control, {"paused": True})
        assert not search()
        job = api("POST", "/reindex")
        assert job["status"] == "success" and job["index_type"] == "pg_full", job
        assert api(path=control)["paused"] and not search()
        api("PUT", control, {"paused": False})
        assert search()
        with monkeypatch.context() as patch:
            patch.setattr(pg, "_publish", fail)
            assert api("POST", "/reindex")["status"] == "failed"
        assert search()
        jobs = api(path="/index-jobs")["items"]
        assert any(j["index_type"] == "pg_incremental" and j["status"] == "failed" for j in jobs)
        api("DELETE", path)
        assert not search()
        assert api(path=control)["withdrawn_count"] == 1
        assert not (knowledge_index_versions.default_index_root() / "current.json").exists()
