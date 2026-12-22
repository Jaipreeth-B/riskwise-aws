from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def client(deps):
    return TestClient(create_app(Settings(), deps=deps))


def test_chat_and_report_download(deps):
    with client(deps) as c:
        r = c.post("/api/chat", json={"message": "Run a full risk report for PRJ-1001"})
        assert r.status_code == 200
        body = r.json()
        assert body["intent"] == "full" and body["report_id"]
        assert f"/api/reports/{body['report_id']}/docx" in body["answer"]

        doc = c.get(f"/api/reports/{body['report_id']}/docx")
        assert doc.status_code == 200 and doc.content.startswith(b"PK")

        detail = c.get(f"/api/reports/{body['report_id']}").json()
        assert detail["kind"] == "full" and detail["items"]

        assert c.get("/api/reports/not-a-valid-id").status_code == 400
        assert c.get("/api/reports/" + "0" * 32 + "/docx").status_code == 404


def test_session_history_is_kept(deps):
    with client(deps) as c:
        sid = c.post("/api/chat", json={"message": "hello"}).json()["session_id"]
        c.post("/api/chat", json={"message": "hello again", "session_id": sid})
        assert len(c.app.state.sessions.history(f"local:{sid}")) == 4


def test_websocket_streams_agent_start_and_updates(deps):
    with client(deps) as c, c.websocket_connect("/api/ws/chat") as ws:
        ws.send_json({"message": "Which deliveries are late on PRJ-1002?"})
        events = []
        while True:
            e = ws.receive_json()
            events.append(e)
            if e["type"] in ("final", "error"):
                break
        assert events[-1]["type"] == "final" and events[-1]["report_id"]
        starts = [e["agent"] for e in events if e["type"] == "agent_start"]
        updates = [e["agent"] for e in events if e["type"] == "agent_update"]
        assert starts == updates == ["router", "scheduler_agent", "reporting_agent"]
        # every agent announces its start before its result
        for agent in updates:
            assert events.index({"type": "agent_start", "agent": agent}) < next(
                i for i, e in enumerate(events) if e["type"] == "agent_update" and e["agent"] == agent
            )


def test_dashboard_scan_and_history(deps):
    with client(deps) as c:
        assert c.get("/api/dashboard").status_code == 404
        scan = c.post("/api/scan").json()
        assert scan["baseline"] is True and scan["report"]["scope"] == "all projects"
        dash = c.get("/api/dashboard").json()
        assert dash["report_id"] == scan["report_id"]
        assert dash["counts"]["items"] == 10

        c.post("/api/chat", json={"message": "schedule for PRJ-1001"})
        history = c.get("/api/reports").json()
        assert [h["kind"] for h in history] == ["schedule", "full"]


def test_memory_search_endpoint(deps):
    with client(deps) as c:
        c.post("/api/scan")
        hits = c.get("/api/memory/search", params={"q": "South Korea strike backlog", "kind": "country_assessment"}).json()
        assert hits and hits[0]["country"] == "South Korea"
        assert c.get("/api/memory/search", params={"q": "x", "kind": "bogus"}).status_code == 422


def test_equipment_endpoint(deps):
    with client(deps) as c:
        rows = c.get("/api/equipment", params={"project_id": "PRJ-1002"}).json()
        assert len(rows) == 5
