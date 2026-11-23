"""FastAPI backend: REST + WebSocket in front of the agent graph.

All routes live under /api so CloudFront can send /api/* to the load balancer
and everything else to the static Next.js site in S3.

    GET  /api/health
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
import re
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from .agents.graph import AGENT_NODES, build_graph, initial_state
from .config import Settings
from .deps import Deps, build_deps
from .jobs.rescan import latest_full_report, run_rescan
from .observability import configure_logging, record_run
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


def _check_report_id(report_id: str) -> None:
    if not REPORT_ID_RE.match(report_id):
        raise HTTPException(status_code=400, detail="invalid report id")


def create_app(settings: Settings | None = None, deps: Deps | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.deps = deps or build_deps(settings)
        app.state.graph = build_graph(app.state.deps)
        app.state.sessions = make_session_store(settings)
        yield

    app = FastAPI(title="RiskWise on AWS", version="1.0.0", lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")
    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    if origins:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])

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

    api = APIRouter(prefix="/api")

    @api.get("/health")
    def health() -> dict:
        return {"status": "ok", "llm": settings.llm_provider, "news": settings.news_provider, "embeddings": settings.embeddings_provider}

    @api.get("/equipment")
    def equipment(request: Request, project_id: str | None = None) -> list[dict]:
        with request.app.state.deps.session_factory() as s:
            stmt = select(Equipment).order_by(Equipment.project_id, Equipment.id)
            if project_id:
                stmt = stmt.where(Equipment.project_id == project_id)
            return [e.to_dict() for e in s.scalars(stmt)]

    @api.post("/chat", response_model=ChatResponse)
    def chat(body: ChatRequest, request: Request) -> dict:
        # A sync endpoint, so FastAPI runs it in a worker thread (the graph and boto3 are blocking).
        state = request.app.state
        session_id = body.session_id or uuid.uuid4().hex
        history = state.sessions.history(session_id)
        started = time.perf_counter()
        final = state.graph.invoke(initial_state(session_id, body.message, history))
        record_run(settings, final, channel="rest", total_ms=(time.perf_counter() - started) * 1000)
        state.sessions.append(session_id, "user", body.message)
        state.sessions.append(session_id, "assistant", final.get("answer", ""))
        return _response(session_id, final)

    @api.websocket("/ws/chat")
    async def ws_chat(ws: WebSocket) -> None:
        await ws.accept()
        state = ws.app.state
        try:
            while True:
                payload = await ws.receive_json()
                message = str(payload.get("message", "")).strip()[:4000]
                session_id = str(payload.get("session_id") or uuid.uuid4().hex)[:64]
                if not message:
                    await ws.send_json({"type": "error", "detail": "message is required"})
                    continue

                history = await run_in_threadpool(state.sessions.history, session_id)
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
                await run_in_threadpool(state.sessions.append, session_id, "user", message)
                await run_in_threadpool(state.sessions.append, session_id, "assistant", final.get("answer", ""))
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
    def scan(request: Request) -> dict:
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

    app.include_router(api)
    return app


app = create_app()
