"""Disposable S7 benchmark. Collect cgroup counters without altering scoring."""
import json, os, sys, time
from pathlib import Path
from sqlalchemy import text
from app.db.session import engine, SessionLocal
from app.services import llm_client, pg_knowledge, rag_llm_review
from scripts.import_knowledge_json import import_knowledge_json

root = Path("/fixtures")
out = Path("/out")


def snapshot(stage):
    with engine.connect() as conn:
        def counters(read):
            cpu = dict(x.split() for x in read("cpu.stat").splitlines())
            return dict(cpu_s=int(cpu["usage_usec"])/1e6,
                        memory=int(read("memory.current")), peak=int(read("memory.peak")))
        pg = counters(lambda name: conn.scalar(text("select pg_read_file(:p)"),{"p":"/sys/fs/cgroup/"+name}))
        app = counters(lambda name: Path("/sys/fs/cgroup",name).read_text())
        size = conn.scalar(text("select pg_database_size(current_database())"))
        row = dict(stage=stage,clock=time.monotonic(),pg=pg,app=app,db_bytes=size)
        print(row)
        with (out/"usage.jsonl").open("a") as f:
            print(json.dumps(row),file=f)


def main():
    assert sys.argv[1:]==["--paid"]
    assert engine.url.database=="rag_index_test" and engine.url.host.startswith("rag-test-")
    cfg=llm_client.load_llm_config()
    assert cfg.api_key and cfg.enabled and cfg.provider=="deepseek" and cfg.model=="deepseek-v4-flash"
    assert rag_llm_review.enabled() and pg_knowledge.enabled(None)
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    snapshot("empty")
    import_knowledge_json()
    for name in ("documents/library","cn250/reduced","cn250/library"):
        import_knowledge_json(root/(name+".json"))
    snapshot("documents")
    with SessionLocal.begin() as db:
        stats=pg_knowledge.rebuild(db)
        print(stats)
        assert [stats[k] for k in ("documents","chunks","questions")]==[219,8081,85]
        assert db.scalar(text("select count(*) from public.knowledge_documents where visibility='public'"))==219
    snapshot("indexed")
    from scripts.s7_requests import run
    run(root,out,snapshot)
    snapshot("done")


if __name__=="__main__":
    main()
