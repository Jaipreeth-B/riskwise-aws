"""Sign-in with Amazon Cognito, using a server-side session cookie.

The browser never sees a token. The API runs the OAuth 2.0 authorization code
flow with PKCE itself and keeps the resulting ID token in an HttpOnly cookie, so
injected scripts can't read it. The same cookie also covers the WebSocket
handshake and plain download links, which can't carry an Authorization header.

    GET  /api/auth/login     -> redirect to Cognito (state, nonce and PKCE verifier in a short-lived cookie)
    GET  /api/auth/callback  -> verify state, exchange the code, verify the ID token, set the session cookie
    GET  /api/auth/me        -> who is signed in (401 when nobody is)
    POST /api/auth/logout    -> clear the cookie, return the Cognito logout URL

AUTH_PROVIDER=none (local development only) signs everyone in as "local".
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from starlette.requests import HTTPConnection

from .config import Settings

log = logging.getLogger(__name__)

LOGIN_COOKIE_SECONDS = 600
CALLBACK_PATH = "/api/auth/callback"


@dataclass(frozen=True)
class User:
    id: str
    email: str
    expires_at: float = float("inf")

    @property
    def expired(self) -> bool:
        return time.time() >= self.expires_at


class AuthError(Exception):
    """The request carries no valid session."""


class NoAuth:
    """Local development: a single implicit user."""

    enabled = False

    def user(self, conn: HTTPConnection) -> User:
        return User(id="local", email="local")


class CognitoAuth:
    enabled = True

    def __init__(self, settings: Settings, *, http: httpx.Client | None = None, jwks=None) -> None:
        required = {
            "COGNITO_USER_POOL_ID": settings.cognito_user_pool_id,
            "COGNITO_CLIENT_ID": settings.cognito_client_id,
            "COGNITO_DOMAIN": settings.cognito_domain,
        }
        if missing := [name for name, value in required.items() if not value]:
            raise ValueError(f"AUTH_PROVIDER=cognito needs {', '.join(missing)}")

        self.client_id = settings.cognito_client_id
        self.domain = settings.cognito_domain.rstrip("/")
        self.issuer = f"https://cognito-idp.{settings.aws_region}.amazonaws.com/{settings.cognito_user_pool_id}"
        self.public_url = settings.public_url.rstrip("/")
        self.redirect_uri = self.public_url + CALLBACK_PATH
        # Where the dashboard lives: same origin in production, the Next.js dev server locally.
        self.home_url = (settings.allowed_cors_origins[0] if settings.allowed_cors_origins else self.public_url) + "/"
        self.secure = self.public_url.startswith("https://")
        prefix = "__Host-" if self.secure else ""  # __Host- cookies can't be set or overridden by another subdomain
        self.session_cookie = f"{prefix}riskwise_session"
        self.login_cookie = f"{prefix}riskwise_login"
        self._http = http or httpx.Client(timeout=10)
        self._jwks = jwks or jwt.PyJWKClient(f"{self.issuer}/.well-known/jwks.json", cache_keys=True, timeout=10)

    # ------------------------------------------------------------ session
    def verify(self, token: str, nonce: str | None = None) -> User:
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.client_id,
                issuer=self.issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthError(str(exc)) from exc
        if claims.get("token_use") != "id":
            raise AuthError("not an ID token")
        if nonce is not None and not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
            raise AuthError("nonce mismatch")
        return User(id=claims["sub"], email=str(claims.get("email", "")), expires_at=float(claims["exp"]))

    def user(self, conn: HTTPConnection) -> User:
        token = conn.cookies.get(self.session_cookie)
        if not token:
            raise AuthError("no session")
        return self.verify(token)

    # ------------------------------------------------------------ OAuth flow
    def begin_login(self) -> Response:
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "scope": "openid email",
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        resp = RedirectResponse(f"{self.domain}/oauth2/authorize?{query}", status_code=302)
        self._set_cookie(resp, self.login_cookie, f"{state}.{nonce}.{verifier}", LOGIN_COOKIE_SECONDS)
        return resp

    def finish_login(self, request: Request, code: str, state: str) -> Response:
        parts = request.cookies.get(self.login_cookie, "").split(".")
        if len(parts) != 3 or not hmac.compare_digest(parts[0].encode(), state.encode()):
            raise AuthError("login state mismatch")
        _, nonce, verifier = parts
        try:
            resp = self._http.post(
                f"{self.domain}/oauth2/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": self.client_id,
                    "code": code,
                    "redirect_uri": self.redirect_uri,
                    "code_verifier": verifier,
                },
            )
            resp.raise_for_status()
            token = resp.json()["id_token"]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise AuthError(f"code exchange failed: {type(exc).__name__}") from exc

        user = self.verify(token, nonce=nonce)
        redirect = RedirectResponse(self.home_url, status_code=302)
        self._set_cookie(redirect, self.session_cookie, token, max(0, int(user.expires_at - time.time())))
        self._clear_cookie(redirect, self.login_cookie)
        log.info("signed in", extra={"data": {"event": "login", "user": user.id}})
        return redirect

    def logout(self, response: Response) -> str:
        self._clear_cookie(response, self.session_cookie)
        return f"{self.domain}/logout?" + urlencode({"client_id": self.client_id, "logout_uri": self.home_url})

    def _set_cookie(self, resp: Response, name: str, value: str, max_age: int) -> None:
        # Lax, not Strict: the login cookie has to survive the redirect back from Cognito.
        resp.set_cookie(name, value, max_age=max_age, path="/", secure=self.secure, httponly=True, samesite="lax")

    def _clear_cookie(self, resp: Response, name: str) -> None:
        resp.delete_cookie(name, path="/", secure=self.secure, httponly=True, samesite="lax")


def make_auth(settings: Settings) -> NoAuth | CognitoAuth:
    if settings.auth_provider == "cognito":
        return CognitoAuth(settings)
    if settings.auth_provider == "none":
        log.warning("AUTH_PROVIDER=none: the API is open to anyone who can reach it. Use this for local development only.")
        return NoAuth()
    # A typo must not silently turn authentication off.
    raise ValueError(f"unknown AUTH_PROVIDER {settings.auth_provider!r} (expected 'cognito' or 'none')")


def current_user(request: Request) -> User:
    """FastAPI dependency. Sync, so the (rare) signing-key fetch runs in a worker thread."""
    try:
        return request.app.state.auth.user(request)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail="sign in required") from exc


def origin_allowed(conn: HTTPConnection, settings: Settings) -> bool:
    """CSRF and cross-site WebSocket hijacking check.

    Browsers always send Origin on WebSocket handshakes and cross-site writes. Clients that
    send none aren't browsers, so there is no ambient cookie for another site to abuse.
    """
    origin = conn.headers.get("origin")
    return origin is None or origin in {settings.public_url.rstrip("/"), *settings.allowed_cors_origins}


auth_router = APIRouter(prefix="/api/auth", tags=["auth"])


@auth_router.get("/login")
def login(request: Request) -> Response:
    auth = request.app.state.auth
    if not auth.enabled:
        raise HTTPException(status_code=404, detail="sign-in is disabled")
    return auth.begin_login()


@auth_router.get("/callback")
def callback(request: Request, code: str = "", state: str = "") -> Response:
    auth = request.app.state.auth
    if not auth.enabled:
        raise HTTPException(status_code=404, detail="sign-in is disabled")
    try:
        return auth.finish_login(request, code, state)
    except AuthError as exc:
        log.warning("login failed: %s", exc)
        return RedirectResponse(f"{auth.home_url}?login=failed", status_code=302)


@auth_router.get("/me")
def me(request: Request) -> dict:
    user = current_user(request)
    return {"email": user.email, "auth": request.app.state.auth.enabled}


@auth_router.post("/logout")
def logout(request: Request, response: Response) -> dict:
    auth = request.app.state.auth
    return {"logout_url": auth.logout(response) if auth.enabled else None}
