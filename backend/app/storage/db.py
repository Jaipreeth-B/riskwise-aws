"""Transactional store: equipment schedules, risk results, report history and vector memory.

Uses SQLAlchemy, so the same code runs on SQLite locally and on Amazon RDS for
PostgreSQL in the cloud (DATABASE_URL=postgresql+psycopg://...). On PostgreSQL
the memory table uses a native pgvector `vector(256)` column.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import JSON, Date, DateTime, Integer, String, Text, create_engine, func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.types import TypeDecorator

SEED_PATH = Path(__file__).resolve().parent.parent / "data" / "seed_equipment.json"
EMBED_DIM = 256


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class EmbeddingType(TypeDecorator):
    """pgvector `vector(N)` on PostgreSQL, JSON-encoded text everywhere else."""

    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            from pgvector.sqlalchemy import Vector

            return dialect.type_descriptor(Vector(EMBED_DIM))
        return dialect.type_descriptor(Text())

    def process_bind_param(self, value, dialect):
        if value is None or dialect.name == "postgresql":
            return value  # pgvector's own bind processor formats the list
        return json.dumps([round(float(x), 6) for x in value])

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):
            return [float(x) for x in json.loads(value)]
        return [float(x) for x in value]


class Base(DeclarativeBase):
    pass


class Equipment(Base):
    __tablename__ = "equipment"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(32), index=True)
    project_name: Mapped[str] = mapped_column(String(200))
    project_country: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(200))
    manufacturer: Mapped[str] = mapped_column(String(200))
    manufacturing_country: Mapped[str] = mapped_column(String(80), index=True)
    criticality: Mapped[int] = mapped_column(Integer)
    lead_time_days: Mapped[int] = mapped_column(Integer)
    po_date: Mapped[date] = mapped_column(Date)
    required_on_site: Mapped[date] = mapped_column(Date)
    expected_delivery: Mapped[date] = mapped_column(Date)
    actual_delivery: Mapped[date | None] = mapped_column(Date, nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "project_country": self.project_country,
            "name": self.name,
            "manufacturer": self.manufacturer,
            "manufacturing_country": self.manufacturing_country,
            "criticality": self.criticality,
            "lead_time_days": self.lead_time_days,
            "po_date": self.po_date.isoformat(),
            "required_on_site": self.required_on_site.isoformat(),
            "expected_delivery": self.expected_delivery.isoformat(),
            "actual_delivery": self.actual_delivery.isoformat() if self.actual_delivery else None,
        }


class RiskResult(Base):
    __tablename__ = "risk_results"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(32), index=True)
    equipment_id: Mapped[str] = mapped_column(String(32), index=True)
    schedule_score: Mapped[int] = mapped_column(Integer)
    political_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    overall_score: Mapped[int] = mapped_column(Integer)
    overall_level: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReportRecord(Base):
    """Report history: metadata plus the full structured report as JSON."""

    __tablename__ = "reports"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # full | schedule
    title: Mapped[str] = mapped_column(String(300))
    scope: Mapped[str] = mapped_column(String(64), index=True)
    location: Mapped[str] = mapped_column(String(500))
    counts: Mapped[dict] = mapped_column(JSON)
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    def summary(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "scope": self.scope,
            "counts": self.counts,
            "summary": self.payload.get("summary", ""),
            "created_at": self.created_at.isoformat(),
        }


class MemoryChunk(Base):
    """Long-term agent memory: past assessments, report summaries and news, with embeddings."""

    __tablename__ = "memory_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)  # country_assessment | report_summary | news
    ref: Mapped[str | None] = mapped_column(String(500), nullable=True, index=True)
    country: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    model: Mapped[str] = mapped_column(String(100))  # embedding model, so vector spaces never mix
    content: Mapped[str] = mapped_column(Text)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    embedding: Mapped[list[float]] = mapped_column(EmbeddingType())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


def make_engine(url: str) -> Engine:
    kwargs: dict = {}
    if url.startswith("sqlite"):
        path = url.split("///", 1)[-1]
        if path and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_pre_ping"] = True
    return create_engine(url, **kwargs)


def init_db(engine: Engine, today: date | None = None, seed_path: Path = SEED_PATH) -> sessionmaker[Session]:
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:  # RDS for PostgreSQL ships pgvector; it just needs enabling
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        if session.scalar(select(func.count()).select_from(Equipment)) == 0:
            _seed(session, today or date.today(), seed_path)
            session.commit()
    return factory


def connect_db(engine: Engine) -> sessionmaker[Session]:
    """Sessions on a database whose schema is managed elsewhere (app.jobs.migrate)."""
    return sessionmaker(engine, expire_on_commit=False)


def _seed(session: Session, today: date, seed_path: Path) -> None:
    """Seed rows store dates as offsets from today, so the demo data never goes stale."""
    for row in json.loads(seed_path.read_text(encoding="utf-8")):
        required = today + timedelta(days=row["required_offset"])
        expected = required + timedelta(days=row["expected_slip_days"])
        session.add(
            Equipment(
                id=row["id"],
                project_id=row["project_id"],
                project_name=row["project_name"],
                project_country=row["project_country"],
                name=row["name"],
                manufacturer=row["manufacturer"],
                manufacturing_country=row["manufacturing_country"],
                criticality=row["criticality"],
                lead_time_days=row["lead_time_days"],
                po_date=required - timedelta(days=row["lead_time_days"] + 30),
                required_on_site=required,
                expected_delivery=expected,
                actual_delivery=expected if row.get("delivered") else None,
            )
        )
