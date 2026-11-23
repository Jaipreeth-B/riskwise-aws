"""Intent router: picks which agent path a query takes.

Keyword rules run first (fast, free, predictable). The LLM is only asked when
the rules can't tell, and its answer is validated against a fixed set of intents.
"""

from __future__ import annotations

import re
import time

from ..deps import Deps
from ..llm import safe_complete
from .state import RiskState, trace_event

INTENTS = ("general", "schedule", "full")

POLITICAL_KW = (
    "politic*", "geopolit*", "tariff*", "sanction*", "country", "countries", "news", "labor", "labour",
    "strike", "trade", "export control", "election", "war", "conflict", "full", "overall", "comprehensive",
)
SCHEDULE_KW = (
    "schedul*", "delay*", "delivery", "deliveries", "late", "variance", "eta", "lead time", "on track", "overdue",
)
GENERIC_RISK_KW = ("risk*", "report*", "assess*", "docx", "export*")
MEMORY_KW = ("before", "previous", "previously", "last time", "earlier", "history", "historical", "what did we find", "in the past")

PROJECT_RE = re.compile(r"\bPRJ[-\s]?(\d{3,})\b", re.IGNORECASE)

ROUTER_SYSTEM = (
    "Classify a supply-chain assistant query into exactly one word: "
    "'schedule' (delivery dates, delays, equipment status), "
    "'full' (political, tariff, geopolitical or overall risk analysis or a risk report), or "
    "'general' (greetings, help, anything else). Reply with the single word only."
)


def _compile(keywords: tuple[str, ...]) -> re.Pattern:
    """Whole-word match. A trailing '*' marks a stem ('tariff*' matches 'tariffs'); plain words allow a plural 's'."""
    parts = [re.escape(k[:-1]) + r"\w*" if k.endswith("*") else re.escape(k) + "s?" for k in keywords]
    return re.compile(r"\b(?:" + "|".join(parts) + r")\b")


MEMORY_RE = _compile(MEMORY_KW)
POLITICAL_RE = _compile(POLITICAL_KW)
SCHEDULE_RE = _compile(SCHEDULE_KW)
GENERIC_RISK_RE = _compile(GENERIC_RISK_KW)


def classify_keywords(query: str) -> str | None:
    q = query.lower()
    if MEMORY_RE.search(q):
        return "general"  # questions about earlier findings: answered from memory by ASSISTANT_AGENT
    if POLITICAL_RE.search(q):
        return "full"
    if SCHEDULE_RE.search(q):
        return "schedule"
    if GENERIC_RISK_RE.search(q):
        return "full"
    return None


def extract_project_id(query: str) -> str | None:
    m = PROJECT_RE.search(query)
    return f"PRJ-{m.group(1)}" if m else None


def make_router(deps: Deps):
    def router(state: RiskState) -> dict:
        started = time.perf_counter()
        query = state["query"]
        intent, method = classify_keywords(query), "keywords"
        if intent is None:
            raw = safe_complete(deps.llm, ROUTER_SYSTEM, query, max_tokens=5, temperature=0.0)
            word = raw.strip().lower().split()[0].strip(".'\"") if raw and raw.strip() else ""
            intent, method = (word, "llm") if word in INTENTS else ("general", "default")
        project_id = extract_project_id(query)
        return {
            "intent": intent,
            "project_id": project_id,
            "trace": [trace_event("router", started, intent=intent, method=method, project_id=project_id)],
        }

    return router
