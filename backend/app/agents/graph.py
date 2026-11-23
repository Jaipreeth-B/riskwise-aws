"""Orchestrator: a LangGraph state machine wiring the four agents together.

    START -> router --general--> assistant_agent ----------------------------> END
                    --schedule-> scheduler_agent -> reporting_agent ----------> END
                    --full-----> scheduler_agent -> political_risk_agent -> reporting_agent -> END

This replaces the Semantic Kernel selection/termination strategies of the
original Azure build with explicit, testable edges.
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from ..deps import Deps
from .assistant import make_assistant
from .political import make_political
from .reporting import make_reporting
from .router import make_router
from .scheduler import make_scheduler
from .state import RiskState


def build_graph(deps: Deps):
    g = StateGraph(RiskState)
    g.add_node("router", make_router(deps))
    g.add_node("assistant_agent", make_assistant(deps))
    g.add_node("scheduler_agent", make_scheduler(deps))
    g.add_node("political_risk_agent", make_political(deps))
    g.add_node("reporting_agent", make_reporting(deps))

    g.add_edge(START, "router")
    g.add_conditional_edges(
        "router",
        lambda s: s["intent"],
        {"general": "assistant_agent", "schedule": "scheduler_agent", "full": "scheduler_agent"},
    )
    g.add_conditional_edges(
        "scheduler_agent",
        lambda s: "political_risk_agent" if s["intent"] == "full" else "reporting_agent",
        {"political_risk_agent": "political_risk_agent", "reporting_agent": "reporting_agent"},
    )
    g.add_edge("political_risk_agent", "reporting_agent")
    g.add_edge("reporting_agent", END)
    g.add_edge("assistant_agent", END)
    return g.compile()


AGENT_NODES = ("router", "assistant_agent", "scheduler_agent", "political_risk_agent", "reporting_agent")


def initial_state(session_id: str, query: str, history: list[dict] | None = None) -> RiskState:
    return {"session_id": session_id, "query": query, "history": history or [], "trace": []}
