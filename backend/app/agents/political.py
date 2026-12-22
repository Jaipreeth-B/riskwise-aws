"""POLITICAL_RISK_AGENT: news-grounded political, trade and labor risk per manufacturing country.

For each country the SCHEDULER_AGENT flagged:
  1. fetch recent news (news provider = the grounding tool)
  2. ask the LLM for a 1-5 likelihood using ONLY those numbered articles,
     returned as JSON with the article numbers it relied on
  3. fall back to a keyword heuristic if the LLM is unavailable or returns junk
  4. score = likelihood x impact (the most critical equipment from that country)
Every claim keeps a citation back to a source URL.
"""

from __future__ import annotations

import time

from ..deps import Deps
from ..llm import LLMClient, extract_json, safe_complete
from ..risk.matrix import clamp_1_5, score
from ..tools.news import Article
from ..safety import UNTRUSTED_RULE, clean_articles, clean_output, untrusted_block
from .state import RiskState, trace_event

SYSTEM = UNTRUSTED_RULE + """
You are POLITICAL_RISK_AGENT, a geopolitical analyst for supply-chain procurement.
Assess the likelihood that political, trade (tariffs, sanctions, export controls) or labor conditions
in the given manufacturing country disrupt equipment delivery within the next 90 days.
Use ONLY the numbered articles provided. If they show little risk, say so.
Respond with JSON only:
{"likelihood": <integer 1-5>, "drivers": ["<short phrase>", ...], "summary": "<2-3 sentences>", "citations": [<article numbers used>]}"""

RISK_KEYWORDS = {
    "sanction": "sanctions",
    "tariff": "tariffs",
    "export control": "export controls",
    "strike": "labor strikes",
    "union": "labor action",
    "blockade": "transport blockades",
    "protest": "civil unrest",
    "conflict": "conflict",
    "war": "conflict",
    "congestion": "port congestion",
    "backlog": "manufacturer backlog",
    "embargo": "embargo",
    "election": "election uncertainty",
}


def _heuristic(country: str, articles: list[Article]) -> dict:
    drivers: list[str] = []
    cited: list[int] = []
    for n, a in enumerate(articles, start=1):
        title = a.title.lower()
        hits = [label for kw, label in RISK_KEYWORDS.items() if kw in title]
        if hits:
            cited.append(n)
            drivers.extend(h for h in hits if h not in drivers)
    likelihood = clamp_1_5(1 + len(drivers)) if articles else 2
    if not articles:
        text = f"No recent news found for {country}. Using a baseline likelihood."
    elif drivers:
        text = f"Recent coverage of {country} points to {', '.join(drivers)}."
    else:
        text = f"Recent coverage of {country} shows no material disruption signals."
    return {"likelihood": likelihood, "drivers": drivers, "summary": text, "citations": cited[:4], "method": "heuristic"}


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def _llm_assess(llm: LLMClient | None, country: dict, articles: list[Article], prior: dict | None = None) -> dict | None:
    if not articles or llm is None:
        return None
    numbered = "\n".join(f"[{n}] {a.title} ({a.source}, {a.published or 'n/d'})" for n, a in enumerate(articles, 1))
    prompt = (
        f"Manufacturing country: {country['country']}\n"
        f"Equipment sourced from there: {', '.join(country['equipment'])}\n\n"
        + untrusted_block("articles", numbered)
    )
    if prior:
        prompt += (
            f"\n\nPrevious assessment ({prior['meta'].get('as_of', 'earlier')}, context only, not evidence): "
            f"likelihood {prior['meta'].get('likelihood')}\n" + untrusted_block("previous", prior["content"][:400])
        )
    data = extract_json(safe_complete(llm, SYSTEM, prompt, max_tokens=500, temperature=0.1))
    if not data or "likelihood" not in data:
        return None
    try:
        likelihood = clamp_1_5(int(data["likelihood"]))
    except (TypeError, ValueError):
        return None
    cites = [int(c) for c in _as_list(data.get("citations")) if str(c).isdigit() and 1 <= int(c) <= len(articles)]
    return {
        "likelihood": likelihood,
        "drivers": [d for d in (clean_output(d, 60) for d in _as_list(data.get("drivers"))) if d][:5],
        "summary": clean_output(data.get("summary", ""), 800),
        "citations": cites,
        "method": "llm",
    }


def assess_country(llm: LLMClient | None, country: dict, articles: list[Article], prior: dict | None = None) -> dict:
    """LLM assessment grounded in the articles, falling back to the keyword heuristic."""
    return _llm_assess(llm, country, articles, prior) or _heuristic(country["country"], articles)


def _trend(likelihood: int, prior: dict | None) -> str | None:
    if not prior or "likelihood" not in prior.get("meta", {}):
        return None
    before = int(prior["meta"]["likelihood"])
    return "rising" if likelihood > before else "easing" if likelihood < before else "stable"


def make_political(deps: Deps):
    def political_risk_agent(state: RiskState) -> dict:
        started = time.perf_counter()
        countries = state.get("schedule", {}).get("countries", [])

        citations: list[dict] = []          # global, de-duplicated source list
        url_to_id: dict[str, int] = {}
        assessments = []

        for c in countries:
            articles = clean_articles(deps.news.search(c["country"]))
            prior = deps.memory.latest("country_assessment", country=c["country"]) if deps.memory else None
            result = assess_country(deps.llm, c, articles, prior)
            if deps.memory and articles:
                deps.memory.add_many(
                    [{"kind": "news", "content": a.title, "ref": a.url, "country": c["country"], "meta": a.to_dict()} for a in articles]
                )

            citation_ids = []
            for n in result["citations"]:
                a = articles[n - 1]
                if a.url not in url_to_id:
                    citations.append({"id": len(citations) + 1, **a.to_dict()})
                    url_to_id[a.url] = len(citations)
                citation_ids.append(url_to_id[a.url])

            s, level = score(result["likelihood"], c["max_criticality"])
            assessments.append(
                {
                    "country": c["country"],
                    "equipment": c["equipment"],
                    "likelihood": result["likelihood"],
                    "impact": c["max_criticality"],
                    "score": s,
                    "level": level,
                    "drivers": result["drivers"],
                    "summary": result["summary"],
                    "citation_ids": citation_ids,
                    "method": result["method"],
                    "articles_considered": len(articles),
                    "trend": _trend(result["likelihood"], prior),
                    "previous_likelihood": prior["meta"].get("likelihood") if prior else None,
                }
            )

        assessments.sort(key=lambda a: -a["score"])
        return {
            "political": {"countries": assessments, "citations": citations},
            "trace": [
                trace_event(
                    "political_risk_agent",
                    started,
                    countries=len(assessments),
                    methods=sorted({a["method"] for a in assessments}),
                )
            ],
        }

    return political_risk_agent
