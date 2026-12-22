"""Prepare the database, then give the app a user that can do no more than it needs.

    python -m app.jobs.migrate

Runs as the database owner, in its own container, before the API starts (see infra/).
It creates the pgvector extension, tables and seed data, then creates or updates the
login in APP_DB_USER / APP_DB_PASSWORD. That user can read everything and add new
rows, but can't update, delete, change the schema or create other users.

Safe to run on every deploy, and from several tasks at once.
"""

from __future__ import annotations

import logging
import os
import sys

from psycopg import sql
from sqlalchemy.engine import Engine

from ..config import Settings
from ..observability import configure_logging
from ..storage.db import Base, init_db, make_engine

log = logging.getLogger(__name__)

LOCK_ID = 7_474_001  # any constant: serialises concurrent migrations
READ_ONLY = {"equipment"}  # the app never writes the equipment schedule


def migrate(engine: Engine, app_user: str, app_password: str) -> None:
    if engine.dialect.name != "postgresql":
        raise ValueError("app.jobs.migrate is for PostgreSQL. SQLite needs no setup.")
    if not app_user or not app_password:
        raise ValueError("APP_DB_USER and APP_DB_PASSWORD must be set")

    raw = engine.raw_connection()
    try:
        conn = raw.driver_connection
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_lock(%s)", (LOCK_ID,))
        conn.commit()
        try:
            init_db(engine)
            _grant(cur, app_user, app_password)
            conn.commit()
        finally:
            conn.rollback()
            cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_ID,))
            conn.commit()
    finally:
        raw.close()


def _grant(cur, app_user: str, app_password: str) -> None:
    role = sql.Identifier(app_user)
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (app_user,))
    verb = sql.SQL("ALTER" if cur.fetchone() else "CREATE")
    cur.execute(
        sql.SQL("{} ROLE {} LOGIN NOCREATEDB NOCREATEROLE PASSWORD {}").format(verb, role, sql.Literal(app_password))
    )
    cur.execute("SELECT current_database()")
    database = sql.Identifier(cur.fetchone()[0])
    cur.execute(sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
    cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database, role))
    cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
    for table in Base.metadata.sorted_tables:
        ident = sql.Identifier(table.name)
        cur.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(ident, role))
        rights = sql.SQL("SELECT" if table.name in READ_ONLY else "SELECT, INSERT")
        cur.execute(sql.SQL("GRANT {} ON {} TO {}").format(rights, ident, role))
    cur.execute(sql.SQL("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {}").format(role))


def main() -> int:
    settings = Settings()
    configure_logging(settings)
    migrate(make_engine(settings.database_url), os.getenv("APP_DB_USER", ""), os.getenv("APP_DB_PASSWORD", ""))
    log.info("database ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
