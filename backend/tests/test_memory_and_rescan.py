from datetime import timedelta

from sqlalchemy import Float, select
from sqlalchemy.dialects import postgresql

from app.agents.graph import build_graph, initial_state
from app.jobs.notifier import LogNotifier
from app.jobs.rescan import find_escalations, run_rescan
from app.storage.db import Equipment, MemoryChunk
from app.storage.memory import HashingEmbedder


def test_hashing_embedder_is_normalized_and_similarity_aware():
    e = HashingEmbedder()
    a, b, c = e.embed("port strike in Busan"), e.embed("Busan port workers strike"), e.embed("yen weakness robotics")
    dot = lambda x, y: sum(i * j for i, j in zip(x, y))  # noqa: E731
    assert abs(dot(a, a) - 1.0) < 1e-9
    assert dot(a, b) > dot(a, c)


def test_memory_dedupes_by_ref_and_searches(deps):
    m = deps.memory
    assert m.add("news", "Port workers strike in Hamburg", ref="u1", country="Germany") is True
    assert m.add("news", "Port workers strike in Hamburg", ref="u1", country="Germany") is False
    m.add("news", "Yen weakness helps exporters", ref="u2", country="Japan")
    hits = m.search("Hamburg port strike", k=2)
    assert hits[0]["ref"] == "u1" and hits[0]["score"] > hits[1]["score"]
    assert m.search("strike", kind="news", country="Japan")[0]["ref"] == "u2"


def test_pgvector_query_compiles_to_cosine_operator():
    qvec = [0.0] * 256
    stmt = select(MemoryChunk.id).order_by(MemoryChunk.embedding.op("<=>", return_type=Float)(qvec))
    sql = str(stmt.compile(dialect=postgresql.psycopg.dialect()))
    assert "memory_chunks.embedding <=> %(embedding_1)s" in sql


def test_second_scan_reports_country_trend(deps):
    graph = build_graph(deps)
    first = graph.invoke(initial_state("s", "Full risk report for PRJ-1001"))
    assert all(c["trend"] is None for c in first["political"]["countries"])
    second = graph.invoke(initial_state("s", "Full risk report for PRJ-1001"))
    assert {c["trend"] for c in second["political"]["countries"]} == {"stable"}


def test_assistant_answers_from_memory(deps):
    graph = build_graph(deps)
    graph.invoke(initial_state("s", "Full risk report for all projects"))
    out = graph.invoke(initial_state("s", "What did we find about South Korea before?"))
    assert out["intent"] == "general"
    assert out["trace"][-1]["source"] == "memory"
    assert "South Korea" in out["answer"]


def test_rescan_alerts_only_on_escalation(deps):
    graph, notifier = build_graph(deps), LogNotifier()

    baseline = run_rescan(deps, graph, notifier)
    assert baseline["baseline"] is True and baseline["alerted"] is True  # first scan: every severe item is new

    unchanged = run_rescan(deps, graph, notifier)
    assert unchanged["escalations"] == [] and unchanged["alerted"] is False

    # EQ-004 (Mexico, criticality 3) was 10 days early; push its ETA 40 days past required-on-site.
    with deps.session_factory() as s:
        eq = s.get(Equipment, "EQ-004")
        eq.expected_delivery = eq.required_on_site + timedelta(days=40)
        s.commit()

    escalated = run_rescan(deps, graph, notifier)
    # 40 days late -> schedule likelihood 5 x criticality 3 = 15 -> Critical
    assert escalated["escalations"] == [{"id": "EQ-004", "from": "Medium", "to": "Critical"}]
    subject, message = notifier.sent[-1]
    assert "1 equipment item" in subject and "EQ-004" in message


def test_find_escalations_ignores_downgrades():
    prev = {"items": [{"id": "A", "overall_level": "Critical"}]}
    cur = {"items": [{"id": "A", "overall_level": "High", "overall_score": 12}]}
    assert find_escalations(prev, cur) == []
