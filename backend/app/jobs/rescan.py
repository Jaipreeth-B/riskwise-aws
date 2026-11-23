"""Scheduled portfolio re-scan.

Runs the full multi-agent analysis for all projects, compares the result with
the previous full scan, and alerts (Amazon SNS) when any item *escalates* into
High or Critical. In AWS this runs as an ECS Fargate task on an Amazon
EventBridge schedule (see infra/), using the same container image as the API:

    python -m app.jobs.rescan
"""

from __future__ import annotations

import json
import logging
import sys
import time
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..agents.graph import build_graph, initial_state
from ..config import Settings
from ..deps import Deps, build_deps
from ..observability import configure_logging, record_run
from ..risk.matrix import LEVEL_ORDER
from ..storage.db import ReportRecord
from .notifier import Notifier, make_notifier

log = logging.getLogger(__name__)

RESCAN_QUERY = "Full risk report for all projects"
PORTFOLIO_SCOPE = "all projects"
SEVERE = ("High", "Critical")


def latest_full_report(session_factory: sessionmaker[Session], scope: str = PORTFOLIO_SCOPE) -> dict | None:
    with session_factory() as s:
        rec = s.scalars(
            select(ReportRecord)
            .where(ReportRecord.kind == "full", ReportRecord.scope == scope)
            .order_by(ReportRecord.created_at.desc())
            .limit(1)
        ).first()
        return dict(rec.payload, created_at=rec.created_at.isoformat()) if rec else None


def find_escalations(previous: dict | None, current: dict) -> list[dict]:
    """Items now High/Critical whose level is higher than in the previous scan (or that are new)."""
    before = {i["id"]: i["overall_level"] for i in (previous or {}).get("items", [])}
    return [
        {**i, "previous_level": before.get(i["id"])}
        for i in current["items"]
        if i["overall_level"] in SEVERE and LEVEL_ORDER[i["overall_level"]] > LEVEL_ORDER.get(before.get(i["id"]), -1)
    ]


def _alert_text(report: dict, escalations: list[dict]) -> tuple[str, str]:
    subject = f"RiskWise: {len(escalations)} equipment item(s) escalated to High/Critical"
    lines = [f"Portfolio re-scan as of {report['as_of']} (report {report['report_id']}).", ""]
    for e in escalations:
        lines.append(
            f"- {e['id']} {e['name']} ({e['project_id']}, made in {e['manufacturing_country']}): "
            f"{e['previous_level'] or 'new'} -> {e['overall_level']} (score {e['overall_score']}), "
            f"{e['variance_days']} days variance, {e['category']}."
        )
    if report.get("actions"):
        lines += ["", "Recommended actions:", *[f"- {a}" for a in report["actions"]]]
    lines += ["", "Summary:", report["summary"]]
    return subject, "\n".join(lines)


def run_rescan(deps: Deps, graph, notifier: Notifier | None, settings: Settings | None = None) -> dict:
    previous = latest_full_report(deps.session_factory)
    started = time.perf_counter()
    final = graph.invoke(initial_state(f"rescan-{uuid.uuid4().hex[:8]}", RESCAN_QUERY))
    if settings:
        record_run(settings, final, channel="rescan", total_ms=(time.perf_counter() - started) * 1000)

    report = final["report"]
    escalations = find_escalations(previous, report)
    alerted = False
    if escalations and notifier is not None:
        notifier.notify(*_alert_text(report, escalations))
        alerted = True
    return {
        "report_id": report["report_id"],
        "baseline": previous is None,
        "escalations": [{"id": e["id"], "from": e["previous_level"], "to": e["overall_level"]} for e in escalations],
        "alerted": alerted,
        "counts": report["counts"],
    }


def main() -> int:
    settings = Settings()
    configure_logging(settings)
    deps = build_deps(settings)
    result = run_rescan(deps, build_graph(deps), make_notifier(settings), settings)
    log.info("rescan complete", extra={"data": {"event": "rescan", **result}})
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
