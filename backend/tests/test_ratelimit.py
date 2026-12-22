from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.ratelimit import RateLimiter


def test_windows_slide_and_users_are_separate():
    now = [0.0]
    limiter = RateLimiter((2, 60), (3, 1000), clock=lambda: now[0])
    assert limiter.check("a") == limiter.check("a") == 0
    assert limiter.check("a") == 60  # minute window full
    assert limiter.check("b") == 0
    now[0] = 61
    assert limiter.check("a") == 0
    assert limiter.check("a") == 1000 - 61  # long window full
    now[0] = 1001
    assert limiter.check("a") == 0


def test_limits_apply_to_rest_websocket_and_scans(deps):
    settings = Settings(chat_per_minute=2, scans_per_hour=1)
    with TestClient(create_app(settings, deps=deps)) as c:
        assert c.post("/api/chat", json={"message": "hello"}).status_code == 200
        with c.websocket_connect("/api/ws/chat") as ws:
            ws.send_json({"message": "hello"})
            while ws.receive_json()["type"] != "final":
                pass
            ws.send_json({"message": "hello"})  # REST and WebSocket share one budget
            assert "limit" in ws.receive_json()["detail"]
        blocked = c.post("/api/chat", json={"message": "hello"})
        assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
        assert c.post("/api/scan").status_code == 200
        assert c.post("/api/scan").status_code == 429
