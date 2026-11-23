from app.agents.graph import build_graph, initial_state
from app.agents.router import classify_keywords, extract_project_id


def run(deps, query):
    return build_graph(deps).invoke(initial_state("s1", query))


def test_router_rules():
    assert classify_keywords("hello there") is None
    assert classify_keywords("which deliveries are late?") == "schedule"
    assert classify_keywords("tariff exposure for our vendors") == "full"
    assert classify_keywords("give me a risk report") == "full"
    assert classify_keywords("what did we find about port congestion before?") == "general"
    assert extract_project_id("status of prj 1002 please") == "PRJ-1002"


def test_router_matches_whole_words_only():
    # 'eta' in 'metal', 'war' in 'warehouse', 'late' in 'translate' must not trigger
    assert classify_keywords("translate the metal warehouse details") is None
    assert classify_keywords("what's the ETA?") == "schedule"
    assert classify_keywords("any sanctions news") == "full"


def test_general_query_goes_to_assistant(deps):
    out = run(deps, "hi, what can you do?")
    assert out["intent"] == "general"
    assert [t["agent"] for t in out["trace"]] == ["router", "assistant_agent"]
    assert "PRJ-1001" in out["answer"]


def test_schedule_query_skips_political_agent(deps):
    out = run(deps, "Which deliveries are delayed on PRJ-1001?")
    assert [t["agent"] for t in out["trace"]] == ["router", "scheduler_agent", "reporting_agent"]
    items = out["schedule"]["items"]
    assert {i["project_id"] for i in items} == {"PRJ-1001"}
    assert items[0]["id"] == "EQ-002"  # 48 days late, criticality 5
    assert items[0]["schedule_risk"]["level"] == "Critical"
    assert "political" not in out


def test_full_query_runs_all_agents_with_citations(deps):
    out = run(deps, "Full political and tariff risk report for PRJ-1002")
    assert [t["agent"] for t in out["trace"]] == ["router", "scheduler_agent", "political_risk_agent", "reporting_agent"]
    countries = {c["country"]: c for c in out["political"]["countries"]}
    assert set(countries) == {"South Korea", "China", "Japan", "Vietnam", "Mexico"}
    assert countries["China"]["level"] in ("High", "Critical")
    assert out["political"]["citations"], "political findings must carry sources"
    report = out["report"]
    assert deps.reports.load(report["report_id"]).startswith(b"PK")  # .docx is a zip
    assert "### Sources" in out["answer"]


def test_unknown_project_returns_empty_report(deps):
    out = run(deps, "schedule status for PRJ-9999")
    assert out["schedule"]["items"] == []
    assert "No equipment records" in out["report"]["summary"]
