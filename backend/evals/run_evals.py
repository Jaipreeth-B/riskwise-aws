"""Offline evaluation of the agents' judgment.

    python -m evals.run_evals            # uses LLM_PROVIDER from the environment (mock = heuristics)
    python -m evals.run_evals --judge    # also asks an LLM judge whether each summary is faithful

Suites
  router    - does each query take the intended agent path?
  political - is the 1-5 likelihood in the expected band, are the right articles
              cited and the irrelevant ones left out?
  judge     - (optional, needs Bedrock) LLM-as-judge: is the summary supported by
              the cited articles, with no invented facts?

Exits non-zero when a suite falls below its threshold, so CI can gate on it.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from app.agents.political import assess_country
from app.agents.router import make_router
from app.config import Settings
from app.llm import extract_json, get_llm, safe_complete
from app.tools.news import Article

HERE = Path(__file__).resolve().parent
THRESHOLDS = {"router": 0.9, "political": 0.85, "judge": 0.8}

JUDGE_SYSTEM = """You are a strict evaluator. Given numbered news articles and an analyst's risk summary,
decide whether every factual claim in the summary is supported by the articles. Respond with JSON only:
{"faithful": true|false, "unsupported_claims": ["..."]}"""


def _load(name: str) -> list[dict]:
    return [json.loads(line) for line in (HERE / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def eval_router(llm) -> tuple[float, list[str]]:
    router = make_router(SimpleNamespace(llm=llm))
    cases, failures = _load("router_cases.jsonl"), []
    for c in cases:
        got = router({"query": c["query"]})["intent"]
        if got != c["intent"]:
            failures.append(f"router: {c['query']!r} -> {got}, expected {c['intent']}")
    return 1 - len(failures) / len(cases), failures


def eval_political(llm, judge: bool) -> tuple[float, list[str], float | None]:
    cases, failures = _load("political_cases.jsonl"), []
    judged = faithful = 0
    for c in cases:
        articles = [Article(t, f"https://example.com/eval/{c['name']}/{i}", "eval", "") for i, t in enumerate(c["articles"], 1)]
        result = assess_country(llm, {"country": c["country"], "equipment": ["Test equipment (EQ-0)"]}, articles)
        problems = []
        if not c["likelihood_min"] <= result["likelihood"] <= c["likelihood_max"]:
            problems.append(f"likelihood {result['likelihood']} not in [{c['likelihood_min']}, {c['likelihood_max']}]")
        if missing := set(c.get("must_cite", [])) - set(result["citations"]):
            problems.append(f"missing citations {sorted(missing)}")
        if wrong := set(c.get("must_not_cite", [])) & set(result["citations"]):
            problems.append(f"cited irrelevant articles {sorted(wrong)}")
        if problems:
            failures.append(f"political[{c['name']}] ({result['method']}): " + "; ".join(problems))

        if judge and llm is not None and articles:
            numbered = "\n".join(f"[{i}] {a.title}" for i, a in enumerate(articles, 1))
            verdict = extract_json(
                safe_complete(llm, JUDGE_SYSTEM, f"Articles:\n{numbered}\n\nSummary:\n{result['summary']}", max_tokens=300, temperature=0.0)
            )
            if verdict is not None:
                judged += 1
                if verdict.get("faithful") is True:
                    faithful += 1
                else:
                    failures.append(f"judge[{c['name']}]: unsupported {verdict.get('unsupported_claims')}")
    political_failures = [f for f in failures if f.startswith("political")]
    judge_score = faithful / judged if judged else None
    return 1 - len(political_failures) / len(cases), failures, judge_score


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--judge", action="store_true", help="run the LLM-as-judge faithfulness check (needs Bedrock)")
    args = parser.parse_args()

    settings = Settings()
    llm = get_llm(settings)
    mode = f"bedrock:{settings.bedrock_model_id}" if llm else "mock (deterministic fallbacks)"
    print(f"RiskWise evals - {mode}\n")

    router_score, router_failures = eval_router(llm)
    political_score, political_failures, judge_score = eval_political(llm, args.judge)

    scores = {"router": router_score, "political": political_score}
    if judge_score is not None:
        scores["judge"] = judge_score
    elif args.judge:
        print("judge: skipped (no LLM configured; set LLM_PROVIDER=bedrock)\n")

    ok = True
    for suite, value in scores.items():
        passed = value >= THRESHOLDS[suite]
        ok &= passed
        print(f"{suite:<10} {value:6.1%}  (threshold {THRESHOLDS[suite]:.0%})  {'PASS' if passed else 'FAIL'}")
    for f in router_failures + political_failures:
        print("  -", f)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
