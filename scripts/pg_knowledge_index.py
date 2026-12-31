"""Explicitly rebuild a PostgreSQL search index on an extension-enabled database."""
import argparse

from app.db.session import SessionLocal
from app.services.pg_knowledge import rebuild


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--rebuild", action="store_true")
    actions.add_argument("--install-s7", action="store_true", help="Add missing public S7 documents and publish atomically")
    actions.add_argument("--init", action="store_true", help="Install incremental tables without rebuilding")
    args = parser.parse_args()
    with SessionLocal.begin() as db:
        if args.install_s7:
            from scripts.s7_install import install
            result = install(db)
        elif args.init:
            from app.services.pg_knowledge_worker import initialize
            initialize(db)
            result = "PostgreSQL index schema ready"
        else:
            result = rebuild(db)
    print(result)


if __name__ == "__main__":
    main()
