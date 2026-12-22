"""FastAPI backend: REST + WebSocket in front of the agent graph.

All routes live under /api so CloudFront can send /api/* to the load balancer
and everything else to the static Next.js site in S3.

Everything except /api/health and /api/auth/* needs a signed-in user (see auth.py).

    GET  /api/health               for the load balancer
    GET  /api/status               which providers are configured
    GET  /api/auth/login|callback|me, POST /api/auth/logout
    GET  /api/equipment?project_id=PRJ-1001
    POST /api/chat                 {"message": "...", "session_id": "optional"}
    WS   /api/ws/chat              send {"message", "session_id"}; receive agent_start / agent_update / final events
    GET  /api/dashboard            latest portfolio-wide full report (404 until the first scan)
    POST /api/scan                 run a portfolio-wide full scan now
    GET  /api/reports              report history
    GET  /api/reports/{id}         structured report JSON
    GET  /api/reports/{id}/docx    Word document
    GET  /api/memory/search?q=     semantic search over long-term memory
"""

from __future__ import annotations

import logging
import math
import re
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from .agents.graph import AGENT_NODES, build_graph, initial_state
from .auth import AuthError, User, auth_router, current_user, make_auth, origin_allowed
from .config import Settings
from .deps import Deps, build_deps
from .jobs.rescan import latest_full_report, run_rescan
from .observability import configure_logging, record_run
from .ratelimit import RateLimiter
from .storage.db import Equipment, ReportRecord
from .storage.reports import DOCX_MIME
from .storage.sessions import make_session_store

log = logging.getLogger(__name__)
REPORT_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    session_id: str | None = Field(default=None, max_length=64)


class ChatResponse(BaseModel):
    session_id: str
    intent: str
    answer: str
    report_id: str | None = None
    trace: list[dict]


def _response(session_id: str, final: dict) -> dict:
    report = final.get("report")
    return {
        "session_id": session_id,
        "intent": final.get("intent", "general"),
        "answer": final.get("answer", ""),
        "report_id": report["report_id"] if report else None,
        "trace": final.get("trace", []),
    }


def _enforce(limiter: RateLimiter, user: User) -> None:
    if wait := limiter.check(user.id):
        raise HTTPException(status_code=429, detail=_busy(wait), headers={"Retry-After": str(math.ceil(wait))})


def _busy(wait: float) -> str:
    return f"You've reached the request limit. Try again in {math.ceil(wait)} seconds."


def _history_key(user: User, session_id: str) -> str:
    """Chat history is stored per user, so knowing someone's session id reveals nothing."""
    return f"{user.id}:{session_id}"


def _check_report_id(report_id: str) -> None:
    if not REPORT_ID_RE.match(report_id):
        raise HTTPException(status_code=400, detail="invalid report id")


def create_app(settings: Settings | None = None, deps: Deps | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings)
    chat_limit = RateLimiter((settings.chat_per_minute, 60), (settings.chat_per_day, 86_400))
    scan_limit = RateLimiter((settings.scans_per_hour, 3_600))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.deps = deps or build_deps(settings)
        app.state.graph = build_graph(app.state.deps)
        app.state.sessions = make_session_store(settings)
        yield

    app = FastAPI(
        title="RiskWise on AWS",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/api/docs" if settings.api_docs else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if settings.api_docs else None,
    )
    app.state.auth = make_auth(settings)

    @app.middleware("http")
    async def reject_cross_site_writes(request: Request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS") and not origin_allowed(request, settings):
            return JSONResponse({"detail": "cross-site request rejected"}, status_code=403)
        return await call_next(request)

    if settings.allowed_cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.allowed_cors_origins,
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type"],
            allow_credentials=True,
        )

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        started = time.perf_counter()
        request_id = request.headers.get("x-amzn-trace-id") or uuid.uuid4().hex[:12]
        response = await call_next(request)
        if request.url.path != "/api/health":
            log.info(
                "request",
                extra={
                    "data": {
                        "event": "http",
                        "method": request.method,
                        "path": request.url.path,
                        "status": response.status_code,
                        "ms": round((time.perf_counter() - started) * 1000, 1),
                        "request_id": request_id,
                    }
                },
            )
        return response

    @app.get("/api/health")
    def health() -> dict:
        return {"status": "ok"}

    # Every route on this router needs a session, so a new one can't be left open by accident.
    api = APIRouter(prefix="/api", dependencies=[Depends(current_user)])

    @api.get("/status")
    def status() -> dict:
        return {"llm": settings.llm_provider, "news": settings.news_provider, "embeddings": settings.embeddings_provider}

    @api.get("/equipment")
    def equipment(request: Request, project_id: str | None = None) -> list[dict]:
        with request.app.state.deps.session_factory() as s:
            stmt = select(Equipment).order_by(Equipment.project_id, Equipment.id)
            if project_id:
                stmt = stmt.where(Equipment.project_id == project_id)
            return [e.to_dict() for e in s.scalars(stmt)]

    @api.post("/chat", response_model=ChatResponse)
    def chat(body: ChatRequest, request: Request, user: User = Depends(current_user)) -> dict:
        _enforce(chat_limit, user)
        # A sync endpoint, so FastAPI runs it in a worker thread (the graph and boto3 are blocking).
        state = request.app.state
        session_id = body.session_id or uuid.uuid4().hex
        key = _history_key(user, session_id)
        history = state.sessions.history(key)
        started = time.perf_counter()
        final = state.graph.invoke(initial_state(session_id, body.message, history))
        record_run(settings, final, channel="rest", total_ms=(time.perf_counter() - started) * 1000)
        state.sessions.append(key, "user", body.message)
        state.sessions.append(key, "assistant", final.get("answer", ""))
        return _response(session_id, final)

    # Registered on the app, not on `api`: that router's dependency reads an HTTP request.
    @app.websocket("/api/ws/chat")
    async def ws_chat(ws: WebSocket) -> None:
        state = ws.app.state
        if not origin_allowed(ws, settings):
            await ws.close(code=1008)
            return
        try:
            user = await run_in_threadpool(state.auth.user, ws)
        except AuthError:
            await ws.close(code=1008)  # closing before accept() refuses the handshake with a 403
            return
        await ws.accept()
        try:
            while True:
                try:
                    payload = await ws.receive_json()
                except ValueError:
                    payload = None
                if user.expired:
                    await ws.close(code=1008)
                    return
                if not isinstance(payload, dict):
                    await ws.send_json({"type": "error", "detail": "expected a JSON object"})
                    continue
                message = str(payload.get("message", "")).strip()[:4000]
                session_id = str(payload.get("session_id") or uuid.uuid4().hex)[:64]
                if not message:
                    await ws.send_json({"type": "error", "detail": "message is required"})
                    continue

                if wait := chat_limit.check(user.id):
                    await ws.send_json({"type": "error", "detail": _busy(wait)})
                    continue

                key = _history_key(user, session_id)
                history = await run_in_threadpool(state.sessions.history, key)
                final: dict = initial_state(session_id, message, history)
                started = time.perf_counter()
                try:
                    async for mode, chunk in state.graph.astream(final, stream_mode=["tasks", "updates"]):
                        if mode == "tasks":
                            # A task event without "result" is the start of a node.
                            if "result" not in chunk and chunk.get("name") in AGENT_NODES:
                                await ws.send_json({"type": "agent_start", "agent": chunk["name"]})
                            continue
                        for node, delta in chunk.items():
                            if not delta:
                                continue
                            for key, value in delta.items():
                                final[key] = final.get("trace", []) + value if key == "trace" else value
                            await ws.send_json({"type": "agent_update", "agent": node, "trace": delta.get("trace", [])})
                except Exception:
                    log.exception("agent run failed")
                    record_run(settings, final, channel="ws", total_ms=(time.perf_counter() - started) * 1000, ok=False)
                    await ws.send_json({"type": "error", "detail": "The analysis failed. Please try again."})
                    continue

                record_run(settings, final, channel="ws", total_ms=(time.perf_counter() - started) * 1000)
                await run_in_threadpool(state.sessions.append, key, "user", message)
                await run_in_threadpool(state.sessions.append, key, "assistant", final.get("answer", ""))
                await ws.send_json({"type": "final", **_response(session_id, final)})
        except WebSocketDisconnect:
            return

    @api.get("/dashboard")
    def dashboard(request: Request) -> dict:
        report = latest_full_report(request.app.state.deps.session_factory)
        if report is None:
            raise HTTPException(status_code=404, detail="no portfolio scan yet")
        return report

    @api.post("/scan")
    def scan(request: Request, user: User = Depends(current_user)) -> dict:
        _enforce(scan_limit, user)
        state = request.app.state
        # Manual scans don't page anyone. Alerts come from the scheduled job only.
        result = run_rescan(state.deps, state.graph, notifier=None, settings=settings)
        return {**result, "report": latest_full_report(state.deps.session_factory)}

    @api.get("/reports")
    def list_reports(request: Request, limit: int = Query(default=25, ge=1, le=100)) -> list[dict]:
        with request.app.state.deps.session_factory() as s:
            recs = s.scalars(select(ReportRecord).order_by(ReportRecord.created_at.desc()).limit(limit))
            return [r.summary() for r in recs]

    @api.get("/reports/{report_id}")
    def get_report(report_id: str, request: Request) -> dict:
        _check_report_id(report_id)
        with request.app.state.deps.session_factory() as s:
            rec = s.get(ReportRecord, report_id)
            if rec is None:
                raise HTTPException(status_code=404, detail="report not found")
            return dict(rec.payload, created_at=rec.created_at.isoformat())

    @api.get("/reports/{report_id}/docx")
    def download_report(report_id: str, request: Request) -> Response:
        _check_report_id(report_id)
        data = request.app.state.deps.reports.load(report_id)
        if data is None:
            raise HTTPException(status_code=404, detail="report not found")
        return Response(
            content=data,
            media_type=DOCX_MIME,
            headers={"Content-Disposition": f'attachment; filename="riskwise-{report_id[:8]}.docx"'},
        )

    @api.get("/memory/search")
    def memory_search(
        request: Request,
        q: str = Query(min_length=2, max_length=500),
        k: int = Query(default=5, ge=1, le=20),
        kind: str | None = Query(default=None, pattern="^(country_assessment|report_summary|news)$"),
    ) -> list[dict]:
        memory = request.app.state.deps.memory
        return memory.search(q, k=k, kind=kind) if memory else []

    app.include_router(auth_router)
    app.include_router(api)
    return app


app = create_app()
