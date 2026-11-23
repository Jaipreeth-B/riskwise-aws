"""SCHEDULER_AGENT: reads equipment schedules and computes delivery risk.

No LLM here on purpose. Schedule math has to be exact and reproducible, so this
agent works within strict programmatic limits and hands structured JSON on to
the political and reporting agents.
"""

from __future__ import annotations

import time
from collections import Counter, defaultdict
from dataclasses import asdict

from sqlalchemy import select

from ..deps import Deps
from ..risk.matrix import LEVEL_ORDER, assess_schedule
from ..storage.db import Equipment
from .state import RiskState, trace_event


def make_scheduler(deps: Deps):
    def scheduler_agent(state: RiskState) -> dict:
        started = time.perf_counter()
        today = deps.today()
        project_id = state.get("project_id")

        with deps.session_factory() as s:
            stmt = select(Equipment).order_by(Equipment.project_id, Equipment.id)
            if project_id:
                stmt = stmt.where(Equipment.project_id == project_id)
            rows = s.scalars(stmt).all()

        items = []
        for eq in rows:
            risk = assess_schedule(
                required_on_site=eq.required_on_site,
                expected_delivery=eq.expected_delivery,
                actual_delivery=eq.actual_delivery,
                criticality=eq.criticality,
                today=today,
            )
            items.append({**eq.to_dict(), "schedule_risk": asdict(risk)})

        # Worst first: level, then score, then the larger slip breaks ties.
        items.sort(
            key=lambda i: (
                -LEVEL_ORDER[i["schedule_risk"]["level"]],
                -i["schedule_risk"]["score"],
                -i["schedule_risk"]["variance_days"],
            )
        )

        # Country exposure, passed on to POLITICAL_RISK_AGENT (only undelivered items count).
        exposure: dict[str, list[dict]] = defaultdict(list)
        for i in items:
            if i["actual_delivery"] is None:
                exposure[i["manufacturing_country"]].append(i)
        countries = sorted(
            (
                {
                    "country": c,
                    "equipment": [f"{i['name']} ({i['id']})" for i in group],
                    "max_criticality": max(i["criticality"] for i in group),
                }
                for c, group in exposure.items()
            ),
            key=lambda c: (-c["max_criticality"], -len(c["equipment"]), c["country"]),
        )[: deps.max_countries]

        summary = {
            "total": len(items),
            "by_category": dict(Counter(i["schedule_risk"]["category"] for i in items)),
            "by_level": dict(Counter(i["schedule_risk"]["level"] for i in items)),
            "projects": sorted({f"{i['project_id']}: {i['project_name']}" for i in items}),
        }
        return {
            "schedule": {
                "as_of": today.isoformat(),
                "project_id": project_id,
                "items": items,
                "summary": summary,
                "countries": countries,
            },
            "trace": [trace_event("scheduler_agent", started, items=len(items), countries=[c["country"] for c in countries])],
        }

    return scheduler_agent
