"""The app's database user, on real PostgreSQL only (CI sets TEST_DATABASE_URL)."""

import os

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from app.agents.graph import build_graph, initial_state
from app.deps import Deps
from app.jobs.migrate import migrate
from app.storage.db import Base, connect_db, make_engine
from app.storage.memory import HashingEmbedder, MemoryStore
from app.storage.reports import LocalReportStore
from app.tools.news import FixtureNews

URL = os.getenv("TEST_DATABASE_URL")


def test_migrate_refuses_sqlite(tmp_path):
    with pytest.raises(ValueError, match="PostgreSQL"):
        migrate(make_engine(f"sqlite:///{tmp_path / 'x.db'}"), "app", "pw")


@pytest.mark.skipif(not URL, reason="needs PostgreSQL")
def test_app_user_can_run_everything_but_change_nothing(tmp_path):
    owner = make_engine(URL)
    Base.metadata.drop_all(owner)
    migrate(owner, "riskwise_app", "first'pw")
    migrate(owner, "riskwise_app", "second'pw")  # repeatable, and rotates the password

    app_url = make_url(URL).set(username="riskwise_app", password="second'pw")
    engine = make_engine(app_url.render_as_string(hide_password=False))
    sessions = connect_db(engine)
    deps = Deps(
        llm=None,
        news=FixtureNews(),
        session_factory=sessions,
        reports=LocalReportStore(tmp_path / "reports"),
        memory=MemoryStore(sessions, HashingEmbedder()),
    )
    final = build_graph(deps).invoke(initial_state("s", "Run a full risk report for all projects"))
    assert final["report"]["counts"]["items"] == 10
    assert deps.memory.search("South Korea strike", k=3)  # memory swallows errors, so check it really wrote

    for statement in (
        "DELETE FROM reports",
        "UPDATE reports SET title = 'x'",
        "INSERT INTO equipment SELECT * FROM equipment",
        "DROP TABLE reports",
        "CREATE TABLE evil (id int)",
        "CREATE ROLE evil",
    ):
        with pytest.raises(ProgrammingError, match="permission denied|must be owner"), engine.begin() as conn:
            conn.execute(text(statement))
