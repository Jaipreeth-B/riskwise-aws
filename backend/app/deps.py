"""Dependency container handed to every agent (makes agents easy to unit-test)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Callable

from sqlalchemy.orm import Session, sessionmaker

from .config import Settings
from .llm import LLMClient, get_llm
from .storage.db import connect_db, init_db, make_engine
from .storage.memory import MemoryStore, make_embedder
from .storage.reports import ReportStore, make_report_store
from .tools.news import NewsProvider, get_news_provider


@dataclass
class Deps:
    llm: LLMClient | None
    news: NewsProvider
    session_factory: sessionmaker[Session]
    reports: ReportStore
    memory: MemoryStore | None = None
    max_countries: int = 5
    today: Callable[[], date] = field(default=date.today)


def build_deps(settings: Settings) -> Deps:
    engine = make_engine(settings.database_url)
    session_factory = init_db(engine) if settings.db_manage_schema else connect_db(engine)
    return Deps(
        llm=get_llm(settings),
        news=get_news_provider(settings),
        session_factory=session_factory,
        reports=make_report_store(settings),
        memory=MemoryStore(session_factory, make_embedder(settings)),
        max_countries=settings.max_countries,
    )
