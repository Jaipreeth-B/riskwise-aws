from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.deps import Deps  # noqa: E402
from app.storage.db import Base, init_db, make_engine  # noqa: E402
from app.storage.memory import HashingEmbedder, MemoryStore  # noqa: E402
from app.storage.reports import LocalReportStore  # noqa: E402
from app.tools.news import FixtureNews  # noqa: E402

TODAY = date(2026, 11, 23)


@pytest.fixture
def deps(tmp_path) -> Deps:
    # SQLite by default; set TEST_DATABASE_URL to run the same suite on PostgreSQL + pgvector (CI does).
    url = os.getenv("TEST_DATABASE_URL")
    engine = make_engine(url or f"sqlite:///{tmp_path / 'test.db'}")
    if url:
        Base.metadata.drop_all(engine)  # fresh schema and seed data for every test
    session_factory = init_db(engine, today=TODAY)
    return Deps(
        llm=None,
        news=FixtureNews(),
        session_factory=session_factory,
        reports=LocalReportStore(tmp_path / "reports"),
        memory=MemoryStore(session_factory, HashingEmbedder()),
        today=lambda: TODAY,
    )
