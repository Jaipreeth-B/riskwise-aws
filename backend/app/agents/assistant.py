"""ASSISTANT_AGENT: the human-facing layer for greetings, help and questions about past findings.

It does retrieval-augmented generation (RAG) over long-term memory: past country
assessments, report summaries and news headlines, retrieved by vector similarity
(pgvector on RDS).
"""

from __future__ import annotations

import time

from sqlalchemy import select

from ..deps import Deps
from ..llm import safe_complete
from ..storage.db import Equipment
from ..safety import UNTRUSTED_RULE, untrusted_block
from .state import RiskState, trace_event

SYSTEM = UNTRUSTED_RULE + """
You are ASSISTANT_AGENT in RiskWise, a supply-chain risk assistant for equipment expeditors.
You can route users to three capabilities:
  - schedule risk: delivery variances and delay probability per equipment item
  - political & trade risk: tariffs, sanctions, labor and geopolitical risk per manufacturing country, with cited news
  - full risk reports exported as Word documents
You may also be given MEMORY: excerpts from earlier assessments and news. Use them to answer questions about past
findings, and mention their dates. Answer briefly in markdown. Never invent schedule data, risk scores or events
that are not in MEMORY. For fresh numbers, suggest a new analysis (for example "Run a full risk report for PRJ-1001")."""

GREETINGS = ("hi", "hello", "hey", "help", "what can you do", "who are you", "thanks", "thank you")


def _projects(deps: Deps) -> list[tuple[str, str]]:
    with deps.session_factory() as s:
        rows = s.execute(select(Equipment.project_id, Equipment.project_name).distinct().order_by(Equipment.project_id))
        return [(r[0], r[1]) for r in rows]


def _is_smalltalk(query: str) -> bool:
    q = query.lower().strip(" ?!.")
    return len(q.split()) <= 6 and any(q.startswith(g) or q == g for g in GREETINGS)


def make_assistant(deps: Deps):
    def assistant_agent(state: RiskState) -> dict:
        started = time.perf_counter()
        query = state["query"]
        projects = _projects(deps)
        project_lines = "\n".join(f"- `{pid}`: {name}" for pid, name in projects)

        memories: list[dict] = []
        if deps.memory and not _is_smalltalk(query):
            seen: set[str] = set()
            for m in deps.memory.search(query, k=8):
                # Repeated scans store identical assessments; show each finding once (newest wins ties).
                if m.get("score", 0) >= deps.memory.min_relevance and m["content"] not in seen:
                    seen.add(m["content"])
                    memories.append(m)
            memories = memories[:5]
        memory_lines = "\n".join(f"- ({(m['created_at'] or '')[:10]}, {m['kind']}) {m['content'][:400]}" for m in memories)

        history = "\n".join(f"{m['role']}: {m['content'][:500]}" for m in state.get("history", [])[-6:])
        prompt = (
            f"Known projects:\n{project_lines}\n\nMEMORY:\n{untrusted_block('memory', memory_lines or '(none relevant)')}\n\n"
            f"Conversation so far:\n{history}\n\nuser: {query}"
        )
        answer = safe_complete(deps.llm, SYSTEM, prompt, max_tokens=600, temperature=0.3)
        source = "llm"
        if answer is None and memories:
            source = "memory"
            answer = "Here's what I found in earlier assessments:\n\n" + memory_lines + (
                "\n\nFor up-to-date numbers, ask me to *run a full risk report*."
            )
        elif answer is None:
            source = "template"
            answer = (
                "Hi, I'm **RiskWise**. I watch your equipment deliveries for schedule, political and trade risk.\n\n"
                f"**Projects I track:**\n{project_lines}\n\n"
                "**Try asking:**\n"
                "- *Which deliveries are delayed on PRJ-1001?*\n"
                "- *What's the political and tariff risk for PRJ-1002?*\n"
                "- *Generate a full risk report*\n"
                "- *What did we find about port congestion before?* (searches past assessments)"
            )
        return {
            "answer": answer,
            "trace": [trace_event("assistant_agent", started, source=source, memories=len(memories))],
        }

    return assistant_agent
