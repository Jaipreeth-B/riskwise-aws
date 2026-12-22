"""REPORTING_AGENT: puts everything together into one cited risk report.

  * merges schedule risk and political risk per item using the risk matrix
  * writes deterministic, traceable recommended actions
  * has the LLM write the executive summary only (from a digest, with citations)
  * exports a DOCX to the report store (S3) and saves results to the database
"""

from __future__ import annotations

import json
import re
import time
import uuid

from ..deps import Deps
from ..llm import safe_complete
from ..reports.docx_builder import build_docx
from ..risk.matrix import format_probability, level_for, score
from ..storage.db import ReportRecord, RiskResult
from ..safety import UNTRUSTED_RULE, clean_output, markdown_escape, untrusted_block
from .state import RiskState, trace_event

SUMMARY_SYSTEM = UNTRUSTED_RULE + """
You are REPORTING_AGENT. Write a 3-5 sentence executive summary of a supply-chain risk
assessment for procurement leadership, using ONLY the facts in the JSON digest. Lead with the most severe risks.
When you use a political finding, cite its sources as [n] using the given citation ids. Do not invent numbers,
dates, sources or recommendations. Plain prose, no headings or bullet points."""

SEVERE = ("High", "Critical")
TREND_LABEL = {"rising": "↑ rising", "easing": "↓ easing", "stable": "→ stable"}
CITATION_MARK = re.compile(r"\s?\[\d+\]")


def merge_items(schedule: dict, political: dict | None) -> list[dict]:
    """Overall item risk = the higher of its schedule score and its country's political score."""
    country_likelihood = {c["country"]: c["likelihood"] for c in (political or {}).get("countries", [])}
    merged = []
    for i in schedule["items"]:
        sr = i["schedule_risk"]
        pol_score = None
        if i["actual_delivery"] is None and i["manufacturing_country"] in country_likelihood:
            pol_score, _ = score(country_likelihood[i["manufacturing_country"]], i["criticality"])
        overall = max(sr["score"], pol_score or 0)
        merged.append(
            {
                "id": i["id"],
                "project_id": i["project_id"],
                "name": i["name"],
                "manufacturer": i["manufacturer"],
                "manufacturing_country": i["manufacturing_country"],
                "criticality": i["criticality"],
                "required_on_site": i["required_on_site"],
                "expected_delivery": i["expected_delivery"],
                "variance_days": sr["variance_days"],
                "delay_probability": sr["delay_probability"],
                "category": sr["category"],
                "schedule_score": sr["score"],
                "political_score": pol_score,
                "overall_score": overall,
                "overall_level": level_for(overall),
            }
        )
    merged.sort(key=lambda r: (-r["overall_score"], -r["variance_days"], r["id"]))
    return merged


def build_actions(items: list[dict], countries: list[dict]) -> list[str]:
    actions = []
    for r in items:
        if r["overall_level"] not in SEVERE:
            continue
        if r["variance_days"] > 0 and r["category"] != "Delivered":
            actions.append(
                f"Expedite {r['name']} ({r['id']}): forecast {r['variance_days']} days late vs. required-on-site "
                f"({format_probability(r['delay_probability'])} delay probability). Escalate with {r['manufacturer']} and evaluate "
                "air freight, partial shipment or a re-sequenced installation."
            )
    for c in countries:
        if c["level"] in SEVERE:
            drivers = ", ".join(c["drivers"]) or "elevated political risk"
            actions.append(
                f"Review {c['country']} exposure ({'; '.join(c['equipment'])}): {drivers}. "
                "Confirm tariff/export-control classification, add buffer time, or line up an alternate source."
            )
    return actions[:6]


def _keep_known_citations(text: str, citations: list[dict]) -> str:
    """Drop [n] markers that don't point at a real source."""
    known = {str(c["id"]) for c in citations}
    return CITATION_MARK.sub(lambda m: m.group(0) if m.group(0).strip(" []") in known else "", text)


def _template_summary(items: list[dict], countries: list[dict], scope: str) -> str:
    if not items:
        return f"No equipment records were found for {scope}."
    severe = [r for r in items if r["overall_level"] in SEVERE]
    parts = [f"{len(severe)} of {len(items)} equipment items in {scope} are rated High or Critical."]
    if items[0]["overall_level"] in SEVERE:
        top = items[0]
        parts.append(
            f"The top risk is {top['name']} ({top['id']}, {top['manufacturing_country']}), "
            f"{top['category'].lower()} at {top['variance_days']} days variance."
        )
    if countries:
        c = countries[0]
        cites = "".join(f"[{i}]" for i in c["citation_ids"])
        parts.append(f"The highest country risk is {c['country']} ({c['level']}, score {c['score']}) {cites}.".replace(" .", "."))
    return " ".join(parts)


def _to_markdown(report: dict) -> str:
    lines = [
        f"## {report['title']}",
        f"*As of {report['as_of']} · {report['scope']}*",
        "",
        f"**Executive summary.** {report['summary']}",
        "",
    ]
    if report["actions"]:
        lines += ["### Recommended actions", *[f"- {a}" for a in report["actions"]], ""]

    lines += [
        "### Equipment risk register",
        "| ID | Equipment | Mfg country | Variance (d) | Delay prob. | Status | Overall |",
        "|---|---|---|---:|---:|---|---|",
        *[
            f"| {r['id']} | {r['name']} | {r['manufacturing_country']} | {r['variance_days']} | "
            f"{format_probability(r['delay_probability'])} | {r['category']} | **{r['overall_level']}** ({r['overall_score']}) |"
            for r in report["items"]
        ],
        "",
    ]
    if report["countries"]:
        lines += [
            "### Political & trade risk",
            "| Country | L | I | Score | Level | Trend | Drivers | Sources |",
            "|---|---:|---:|---:|---|---|---|---|",
            *[
                f"| {c['country']} | {c['likelihood']} | {c['impact']} | {c['score']} | **{c['level']}** | "
                f"{TREND_LABEL.get(c.get('trend'), 'new')} | "
                f"{', '.join(c['drivers']) or 'none identified'} | {' '.join(f'[{i}]' for i in c['citation_ids']) or '-'} |"
                for c in report["countries"]
            ],
            "",
        ]
    if report["citations"]:
        lines += ["### Sources", *[f"{c['id']}. [{markdown_escape(c['title'])}]({c['url']}) · {c['source']} {c['published']}".rstrip() for c in report["citations"]], ""]
    lines.append(f"📄 [Download the Word report](/api/reports/{report['report_id']}/docx)")
    return "\n".join(lines)


def make_reporting(deps: Deps):
    def reporting_agent(state: RiskState) -> dict:
        started = time.perf_counter()
        schedule = state["schedule"]
        political = state.get("political")
        countries = (political or {}).get("countries", [])
        citations = (political or {}).get("citations", [])
        scope = schedule["project_id"] or "all projects"

        items = merge_items(schedule, political)
        actions = build_actions(items, countries)

        digest = {
            "scope": scope,
            "as_of": schedule["as_of"],
            "items": [
                {k: r[k] for k in ("id", "name", "manufacturing_country", "variance_days", "delay_probability", "category", "overall_level")}
                for r in items[:8]
            ],
            "countries": [{k: c[k] for k in ("country", "level", "score", "drivers", "summary", "citation_ids")} for c in countries],
            "citations": [{"id": c["id"], "title": c["title"]} for c in citations],
        }
        summary = safe_complete(deps.llm, SUMMARY_SYSTEM, untrusted_block("digest", json.dumps(digest, indent=1)), max_tokens=400, temperature=0.2)
        summary = _keep_known_citations(clean_output(summary, 1500), citations) if summary else None
        summary_source = "llm" if summary else "template"
        summary = summary or _template_summary(items, countries, scope)

        report_id = uuid.uuid4().hex
        kind = "full" if political is not None else "schedule"
        label = "Full Supply Chain Risk Report" if kind == "full" else "Schedule Risk Report"
        counts = {
            "items": len(items),
            **{lvl: sum(1 for r in items if r["overall_level"] == lvl) for lvl in ("Critical", "High", "Medium", "Low")},
            "countries_high": sum(1 for c in countries if c["level"] in SEVERE),
        }
        report = {
            "report_id": report_id,
            "kind": kind,
            "title": f"{label}: {scope}",
            "as_of": schedule["as_of"],
            "scope": scope,
            "summary": summary,
            "actions": actions,
            "counts": counts,
            "items": items,
            "countries": countries,
            "citations": citations,
        }

        location = deps.reports.save(report_id, build_docx(report))
        with deps.session_factory() as s:
            s.add_all(
                RiskResult(
                    run_id=report_id,
                    equipment_id=r["id"],
                    schedule_score=r["schedule_score"],
                    political_score=r["political_score"],
                    overall_score=r["overall_score"],
                    overall_level=r["overall_level"],
                )
                for r in items
            )
            s.add(ReportRecord(id=report_id, kind=kind, title=report["title"], scope=scope, location=location, counts=counts, payload=report))
            s.commit()

        if deps.memory:
            deps.memory.add_many(
                [
                    {
                        "kind": "country_assessment",
                        "country": c["country"],
                        "ref": f"{report_id}:{c['country']}",
                        "content": f"{c['country']} political/trade risk {c['level']} (likelihood {c['likelihood']}/5). "
                        f"Drivers: {', '.join(c['drivers']) or 'none'}. {c['summary']}",
                        "meta": {"likelihood": c["likelihood"], "level": c["level"], "score": c["score"], "report_id": report_id, "as_of": schedule["as_of"]},
                    }
                    for c in countries
                ]
                + [
                    {
                        "kind": "report_summary",
                        "ref": report_id,
                        # [n] markers point into this report's source list and mean nothing out of context.
                        "content": f"{report['title']} ({schedule['as_of']}): {CITATION_MARK.sub('', summary).strip()}",
                        "meta": {"report_id": report_id, "as_of": schedule["as_of"], "scope": scope},
                    }
                ]
            )

        return {
            "report": {**report, "location": location},
            "answer": _to_markdown(report),
            "trace": [trace_event("reporting_agent", started, report_id=report_id, summary_source=summary_source)],
        }

    return reporting_agent
