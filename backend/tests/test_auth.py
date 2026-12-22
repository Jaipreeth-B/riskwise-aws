"""Sign-in flow and access control, against a stand-in Cognito with real RSA-signed tokens."""

import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.auth import CognitoAuth, make_auth
from app.config import Settings
from app.main import create_app

SITE = "https://risk.example.com"
SETTINGS = Settings(
    auth_provider="cognito",
    cognito_user_pool_id="us-east-1_test",
    cognito_client_id="client-1",
    cognito_domain="https://login.example.com",
    aws_region="us-east-1",
    public_url=SITE,
    cors_origins="",
    api_docs=False,
)
ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_test"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
COOKIE = "__Host-riskwise_session"


def token(key=KEY, algorithm="RS256", **overrides) -> str:
    now = int(time.time())
    claims = {"sub": "user-1", "email": "ana@example.com", "iss": ISSUER, "aud": "client-1", "token_use": "id", "iat": now, "exp": now + 3600}
    claims.update(overrides)
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm=algorithm)


class FakeCognito:
    """Remembers the nonce from /authorize and returns it in the token, like the real one."""

    nonce = ""
    form: dict = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if self.form.get("code") != "good-code":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"id_token": token(nonce=self.nonce)})


@pytest.fixture
def cognito():
    return FakeCognito()


@pytest.fixture
def client(deps, cognito):
    app = create_app(SETTINGS, deps=deps)
    app.state.auth = CognitoAuth(
        SETTINGS,
        http=httpx.Client(transport=httpx.MockTransport(cognito.handle)),
        jwks=SimpleNamespace(get_signing_key_from_jwt=lambda t: SimpleNamespace(key=KEY.public_key())),
    )
    with TestClient(app, base_url=SITE, follow_redirects=False) as c:
        yield c


def sign_in(c, **claims):
    c.cookies.set(COOKIE, token(**claims))


# ---------------------------------------------------------------- access control
def test_every_api_route_needs_a_session(client):
    open_paths = {"/api/health", "/api/auth/login", "/api/auth/callback", "/api/auth/logout"}
    checked = 0
    # Walk the generated schema, so a route added later is covered without touching this test.
    for path, methods in client.app.openapi()["paths"].items():
        if path in open_paths:
            continue
        for method in methods:
            r = client.request(method.upper(), path.replace("{report_id}", "0" * 32), json={"message": "hi"})
            assert r.status_code == 401, (method, path, r.status_code)
            checked += 1
    assert checked >= 10


def test_docs_are_not_published(client):
    assert client.get("/api/docs").status_code == client.get("/api/openapi.json").status_code == 404


def test_health_reveals_nothing(client):
    assert client.get("/api/health").json() == {"status": "ok"}


def test_valid_session_is_accepted(client):
    sign_in(client)
    assert client.get("/api/auth/me").json() == {"email": "ana@example.com", "auth": True}
    assert client.get("/api/reports").status_code == 200


@pytest.mark.parametrize(
    "bad",
    [
        {"exp": int(time.time()) - 10},
        {"aud": "another-app"},
        {"iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_other"},
        {"token_use": "access"},
        {"sub": None},
        {"exp": None},
        {"key": OTHER_KEY},
        {"key": "x" * 32, "algorithm": "HS256"},
        {"key": None, "algorithm": "none"},
    ],
)
def test_bad_tokens_are_rejected(client, bad):
    sign_in(client, **bad)
    assert client.get("/api/auth/me").status_code == 401


def test_garbage_cookie_is_rejected(client):
    client.cookies.set(COOKIE, "not-a-token")
    assert client.get("/api/auth/me").status_code == 401


# ---------------------------------------------------------------- login flow
def begin(client, cognito) -> dict:
    r = client.get("/api/auth/login")
    assert r.status_code == 302 and r.headers["location"].startswith("https://login.example.com/oauth2/authorize?")
    query = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    cognito.nonce = query["nonce"]
    return query


def test_login_flow_sets_a_locked_down_cookie(client, cognito):
    query = begin(client, cognito)
    assert query["code_challenge_method"] == "S256" and query["redirect_uri"] == f"{SITE}/api/auth/callback"

    r = client.get("/api/auth/callback", params={"code": "good-code", "state": query["state"]})
    assert r.status_code == 302 and r.headers["location"] == f"{SITE}/"
    cookie = next(h for h in r.headers.get_list("set-cookie") if h.startswith(COOKIE)).lower()
    assert all(flag in cookie for flag in ("httponly", "secure", "samesite=lax", "path=/"))
    assert cognito.form["code_verifier"] and "client_secret" not in cognito.form
    assert client.get("/api/auth/me").json()["email"] == "ana@example.com"

    out = client.post("/api/auth/logout").json()
    assert out["logout_url"].startswith("https://login.example.com/logout?client_id=client-1")
    assert client.get("/api/auth/me").status_code == 401


@pytest.mark.parametrize("case", ["wrong-state", "no-login-cookie", "bad-code", "wrong-nonce", "non-ascii-state"])
def test_login_flow_rejects_tampering(client, cognito, case):
    query = begin(client, cognito)
    code, state = "good-code", query["state"]
    if case == "wrong-state":
        state = "attacker"
    elif case == "non-ascii-state":
        state = "é"
    elif case == "no-login-cookie":
        client.cookies.clear()
    elif case == "bad-code":
        code = "stolen"
    else:
        cognito.nonce = "replayed"
    r = client.get("/api/auth/callback", params={"code": code, "state": state})
    assert r.headers["location"] == f"{SITE}/?login=failed"
    assert client.get("/api/auth/me").status_code == 401


# ---------------------------------------------------------------- cross-site requests
def test_cross_site_writes_are_rejected(client):
    sign_in(client)
    assert client.post("/api/scan", headers={"origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/chat", json={"message": "hi"}, headers={"origin": SITE}).status_code == 200


@pytest.mark.parametrize("signed_in, origin", [(False, SITE), (True, "https://evil.example"), (True, "null")])
def test_websocket_refuses_strangers(client, signed_in, origin):
    if signed_in:
        sign_in(client)
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/api/ws/chat", headers={"origin": origin}):
        pass


def test_websocket_works_when_signed_in_and_survives_junk(client):
    sign_in(client)
    with client.websocket_connect("/api/ws/chat", headers={"origin": SITE}) as ws:
        ws.send_text("not json")
        assert ws.receive_json()["type"] == "error"
        ws.send_json(["not", "an", "object"])
        assert ws.receive_json()["type"] == "error"
        ws.send_json({"message": "hello"})
        while (event := ws.receive_json())["type"] != "final":
            assert event["type"] != "error"


# ---------------------------------------------------------------- isolation and configuration
def test_users_cannot_read_each_others_history(client):
    sign_in(client, sub="user-1")
    sid = client.post("/api/chat", json={"message": "my secret question"}).json()["session_id"]
    sign_in(client, sub="user-2")
    client.post("/api/chat", json={"message": "hello", "session_id": sid})
    store = client.app.state.sessions
    assert len(store.history(f"user-1:{sid}")) == 2
    assert "secret" not in str(store.history(f"user-2:{sid}"))


def test_misconfigured_auth_fails_closed():
    with pytest.raises(ValueError, match="unknown AUTH_PROVIDER"):
        make_auth(Settings(auth_provider="congito"))
    with pytest.raises(ValueError, match="COGNITO_CLIENT_ID"):
        make_auth(Settings(auth_provider="cognito", cognito_client_id=""))
