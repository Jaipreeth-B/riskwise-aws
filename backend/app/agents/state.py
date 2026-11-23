"""Shared graph state. Each agent reads what it needs and writes only its own keys."""

from __future__ import annotations

import operator
import time
from typing import Annotated, TypedDict


class RiskState(TypedDict, total=False):
    session_id: str
    query: str
    history: list[dict]
    intent: str                 # general | schedule | full
    project_id: str | None
    schedule: dict              # written by scheduler_agent
    political: dict             # written by political_risk_agent
    report: dict                # written by reporting_agent
    answer: str                 # markdown returned to the user
    trace: Annotated[list[dict], operator.add]  # appended to by every node


def trace_event(agent: str, started: float, **data) -> dict:
    return {"agent": agent, "ms": round((time.perf_counter() - started) * 1000, 1), **data}
