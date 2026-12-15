"""Versioned FastAPI surface (/v1). Same app for every domain; the domain pack is injected.

Error envelope: {"error": {"code", "message", "correlation_id"}}. Every response carries X-Correlation-ID.
"""
from __future__ import annotations

import asyncio
import json
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import __version__
from .agent import AgentState
from .auth import AuthError, Principal, issue_token, verify_token
from .config import Settings
from .obs import budget_alerts
from .runtime import Runtime, build_runtime
from .store import IdempotencyConflict
from .tools import ToolError
from .erp_api import register_enterprisex_routes

API_PREFIX = "/v1"


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000, description="Natural-language question about authorized records")


class FeedbackIn(BaseModel):
    correlation_id: str = Field(min_length=8, max_length=64)
    rating: int = Field(ge=-1, le=1, description="-1 wrong, 0 neutral, 1 helpful")
    correction: str | None = Field(default=None, max_length=1000)


class DocIn(BaseModel):
    source_ref: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=20000)
    kind: str = "doc"
    access_roles: list[str] = Field(min_length=1)
    attrs: dict = Field(default_factory=dict)
    retention_days: int | None = Field(default=None, ge=1, le=3650)


class AgentRunIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class DecisionIn(BaseModel):
    rationale: str = Field(default="", max_length=500)


class TokenIn(BaseModel):
    tenant_id: str
    user_id: str
    role: str


def _err(status: int, code: str, message: str, cid: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "correlation_id": cid}}, status_code=status,
                        headers={"X-Correlation-ID": cid})


def create_app(settings: Settings | None = None, runtime: Runtime | None = None) -> FastAPI:
    rt = runtime or build_runtime(settings)
    s = rt.settings
    app = FastAPI(title=f"{rt.pack.spec.title} API", version=__version__,
                  description=rt.pack.spec.description + "\n\nGenerated text is labelled and never presented as verified fact.")
    app.state.rt = rt
    cancel_events: dict[str, asyncio.Event] = {}
    run_locks: dict[tuple, asyncio.Lock] = {}

    # ------------------------------------------------------------ middleware
    @app.middleware("http")
    async def correlation(request: Request, call_next):
        cid = request.headers.get("X-Correlation-ID") or uuid.uuid4().hex
        if len(cid) > 64 or not cid.replace("-", "").isalnum():
            cid = uuid.uuid4().hex
        request.state.cid = cid
        try:
            resp = await call_next(request)
        except Exception:  # safe error: never leak internals
            rt.metrics.inc("http_errors_total", code="500")
            return _err(500, "internal_error", "Something went wrong. Quote the correlation id when reporting.", cid)
        resp.headers["X-Correlation-ID"] = cid
        rt.metrics.inc("http_requests_total", status=str(resp.status_code))
        return resp

    @app.exception_handler(RequestValidationError)
    async def _val(request: Request, exc: RequestValidationError):
        fields = [".".join(str(x) for x in e["loc"][1:]) + ": " + e["msg"] for e in exc.errors()[:5]]
        return _err(422, "validation_error", "; ".join(fields), request.state.cid)

    @app.exception_handler(HTTPException)
    async def _http(request: Request, exc: HTTPException):
        code = exc.detail if isinstance(exc.detail, str) else "error"
        return _err(exc.status_code, code, code.replace("_", " "), request.state.cid)

    # ----------------------------------------------------------- dependencies
    def principal(request: Request, authorization: str | None = Header(default=None)) -> Principal:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(401, "missing_token")
        try:
            p = verify_token(s.auth_secret, authorization[7:].strip(), rt.pack.role_scopes)
        except AuthError as e:
            raise HTTPException(401, f"invalid_token:{e}")
        if not rt.limiter.allow(f"{p.tenant_id}:{p.user_id}"):
            rt.metrics.inc("rate_limited_total")
            raise HTTPException(429, "rate_limited")
        request.state.principal = p
        return p

    def need(scope: str):
        def dep(p: Principal = Depends(principal)) -> Principal:
            if not p.has(scope):
                rt.store.audit("authz.denied", tenant_id=p.tenant_id, actor=p.user_id, scope=scope)
                raise HTTPException(403, "forbidden")
            return p
        return dep

    # ------------------------------------------------------------------ ops
    @app.get("/healthz", tags=["ops"])
    def healthz():
        return {"status": "ok", "version": __version__}

    @app.get("/readyz", tags=["ops"])
    def readyz():
        ok = rt.store.ping()
        body = {"status": "ready" if ok else "not_ready", "db": ok, "domain": rt.pack.spec.name,
                "ai_enabled": s.ai_enabled, "agent_enabled": s.agent_enabled, "provider": s.llm_provider,
                "embed_version": rt.embedder.version}
        return JSONResponse(body, status_code=200 if ok else 503)

    @app.get("/metrics", response_class=PlainTextResponse, tags=["ops"])
    def metrics():
        return rt.metrics.render()

    if s.env != "prod":
        @app.post(f"{API_PREFIX}/dev/token", tags=["dev"], summary="Mint a dev token (disabled when APP_ENV=prod)")
        def dev_token(body: TokenIn):
            if body.role not in rt.pack.role_scopes:
                raise HTTPException(400, "unknown_role")
            return {"token": issue_token(s.auth_secret, body.tenant_id, body.user_id, body.role, s.token_ttl_s)}

    if s.env != "prod":
        @app.get(f"{API_PREFIX}/dev/roles", tags=["dev"], summary="Role names for the dev login picker")
        def dev_roles():
            return {"domain": rt.pack.spec.name, "roles": [r.name for r in rt.pack.spec.roles]}

    # --------------------------------------------------------------- domain
    @app.get(f"{API_PREFIX}/domain", tags=["domain"])
    def domain(p: Principal = Depends(principal)):
        sp = rt.pack.spec
        return {"name": sp.name, "title": sp.title, "description": sp.description,
                "roles": [r.model_dump() for r in sp.roles], "your_role": p.role, "your_scopes": sorted(p.scopes),
                "prompt_versions": {"qa": rt.prompts.active_version("qa"), "plan": rt.prompts.active_version("plan"),
                                    "route": rt.prompts.active_version("route")},
                "flags": {"ai_enabled": s.ai_enabled, "agent_enabled": s.agent_enabled},
                "agent_mode": s.agent_mode}

    @app.get(f"{API_PREFIX}/records", tags=["core workflow"], summary="Non-AI record listing (works with AI disabled)")
    def records(p: Principal = Depends(need("records:read"))):
        return {"records": rt.rag.list_documents(p.tenant_id, p.role)}

    # ------------------------------------------------------------ documents
    @app.post(f"{API_PREFIX}/documents", tags=["documents"], status_code=200)
    def ingest(body: DocIn, p: Principal = Depends(need("docs:write"))):
        if set(body.access_roles) - set(rt.pack.role_scopes) - {"*"}:
            raise HTTPException(422, "unknown_access_role")
        out = rt.rag.ingest(tenant_id=p.tenant_id, **body.model_dump())
        rt.store.audit("document.ingest", tenant_id=p.tenant_id, actor=p.user_id, source_ref=body.source_ref, status=out["status"])
        return out

    @app.delete(f"{API_PREFIX}/documents/{{doc_id}}", tags=["documents"])
    def delete_doc(doc_id: str, p: Principal = Depends(need("docs:write"))):
        ok = rt.rag.delete(p.tenant_id, doc_id)
        rt.store.audit("document.delete", tenant_id=p.tenant_id, actor=p.user_id, doc_id=doc_id, ok=ok)
        if not ok:
            raise HTTPException(404, "not_found")
        return {"deleted": True}

    @app.post(f"{API_PREFIX}/documents/{{doc_id}}/revoke", tags=["documents"])
    def revoke_doc(doc_id: str, p: Principal = Depends(need("docs:write"))):
        ok = rt.rag.revoke(p.tenant_id, doc_id)
        rt.store.audit("document.revoke", tenant_id=p.tenant_id, actor=p.user_id, doc_id=doc_id, ok=ok)
        if not ok:
            raise HTTPException(404, "not_found")
        return {"revoked": True}

    @app.post(f"{API_PREFIX}/reindex", tags=["documents"])
    def reindex(p: Principal = Depends(need("docs:write"))):
        out = rt.rag.reindex()
        rt.store.audit("document.reindex", tenant_id=p.tenant_id, actor=p.user_id, **out)
        return out

    # ------------------------------------------------------------------- ask
    @app.post(f"{API_PREFIX}/ask", tags=["assistant"])
    async def ask(body: AskIn, request: Request, p: Principal = Depends(need("ask"))):
        return await rt.ask.ask(p, body.question, request.state.cid)

    @app.post(f"{API_PREFIX}/ask/stream", tags=["assistant"], summary="Server-sent events: meta, token*, done")
    async def ask_stream(body: AskIn, request: Request, p: Principal = Depends(need("ask"))):
        cid = request.state.cid
        ev = cancel_events.setdefault(cid, asyncio.Event())

        async def gen():
            agen = rt.ask.ask_stream(p, body.question, cid)
            try:
                async for item in agen:
                    if ev.is_set() or await request.is_disconnected():
                        rt.metrics.inc("ask_cancelled_total")
                        rt.store.audit("ask.cancelled", tenant_id=p.tenant_id, actor=p.user_id, correlation_id=cid)
                        yield "event: cancelled\ndata: {}\n\n"
                        return
                    yield f"event: {item['event']}\ndata: {json.dumps(item['data'])}\n\n"
            finally:
                await agen.aclose()
                cancel_events.pop(cid, None)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"X-Correlation-ID": cid, "Cache-Control": "no-cache"})

    @app.post(f"{API_PREFIX}/ask/{{correlation_id}}/cancel", tags=["assistant"])
    def cancel(correlation_id: str, p: Principal = Depends(need("ask"))):
        ev = cancel_events.get(correlation_id)
        if ev:
            ev.set()
        return {"cancelled": bool(ev)}

    @app.post(f"{API_PREFIX}/feedback", tags=["assistant"])
    def feedback(body: FeedbackIn, p: Principal = Depends(need("ask"))):
        from .store import new_id, utcnow
        rt.store.execute("INSERT INTO feedback (id, correlation_id, tenant_id, user_id, rating, correction, created_at) "
                         "VALUES (?,?,?,?,?,?,?)", (new_id(), body.correlation_id, p.tenant_id, p.user_id, body.rating,
                                                  body.correction, utcnow()))
        rt.store.audit("feedback", tenant_id=p.tenant_id, actor=p.user_id, correlation_id=body.correlation_id,
                       rating=body.rating, has_correction=bool(body.correction))
        rt.metrics.inc("feedback_total", rating=str(body.rating))
        return {"recorded": True}

    # ----------------------------------------------------------------- tools
    @app.get(f"{API_PREFIX}/tools", tags=["tools"], summary="MCP-compatible manifest of tools this role may use")
    def tools(p: Principal = Depends(need("tools:read"))):
        return {"tools": rt.tools.export_mcp_manifest(p)}

    # ------------------------------------------------------------------ agent
    @app.post(f"{API_PREFIX}/agent/runs", tags=["agent"])
    async def agent_run(body: AgentRunIn, request: Request, p: Principal = Depends(need("ask")),
                        idempotency_key: str | None = Header(default=None)):
        cid = request.state.cid

        async def do() -> dict:
            st = rt.agent.start(p, body.question, cid)
            st = await rt.agent.run(p, st)
            return st.model_dump()

        if idempotency_key:  # retries with the same key return the original run, never a duplicate
            from .store import stable_hash
            key = stable_hash([p.user_id, p.role, idempotency_key])  # a key never exposes another caller's run
            lock = run_locks.setdefault((p.tenant_id, key), asyncio.Lock())
            async with lock:  # concurrent duplicates serialize; the second sees the stored result
                cached = rt.store.one("SELECT request_hash, response FROM idempotency WHERE tenant_id=? AND key=?",
                                      (p.tenant_id, key))
                if cached:
                    if cached["request_hash"] != stable_hash(body.question):
                        raise HTTPException(409, "idempotency_key_reused_with_different_body")
                    return {**json.loads(cached["response"]), "idempotent_replay": True}
                result = await do()
                rt.store.run_idempotent(p.tenant_id, key, body.question, lambda: result)
                return result
        return await do()

    @app.get(f"{API_PREFIX}/agent/runs/{{run_id}}", tags=["agent"])
    def agent_get(run_id: str, p: Principal = Depends(need("ask"))):
        row = rt.store.load_checkpoint(run_id, p.tenant_id)
        if not row or (row["state"]["user_id"] != p.user_id and not p.has("audit:read")):
            raise HTTPException(404, "not_found")
        return row["state"]

    @app.post(f"{API_PREFIX}/agent/runs/{{run_id}}/resume", tags=["agent"])
    async def agent_resume(run_id: str, p: Principal = Depends(need("ask"))):
        try:
            return (await rt.agent.resume(p, run_id)).model_dump()
        except KeyError:
            raise HTTPException(404, "not_found")
        except PermissionError:
            raise HTTPException(403, "forbidden")

    # -------------------------------------------------------------- approvals
    @app.get(f"{API_PREFIX}/approvals", tags=["approvals"])
    def approvals(status: str | None = None, p: Principal = Depends(need("tools:approve"))):
        return {"approvals": rt.tools.list_approvals(p, status)}

    def _decide(approval_id: str, approve: bool, body: DecisionIn, p: Principal):
        try:
            return rt.tools.decide(p, approval_id, approve, body.rationale)
        except ToolError as e:
            code = {"forbidden": 403, "not_found": 404, "self_approval_forbidden": 403}.get(e.code, 400)
            raise HTTPException(code, e.code)

    @app.post(f"{API_PREFIX}/approvals/{{approval_id}}/approve", tags=["approvals"])
    def approve(approval_id: str, body: DecisionIn, p: Principal = Depends(need("tools:approve"))):
        return _decide(approval_id, True, body, p)

    @app.post(f"{API_PREFIX}/approvals/{{approval_id}}/reject", tags=["approvals"])
    def reject(approval_id: str, body: DecisionIn, p: Principal = Depends(need("tools:approve"))):
        return _decide(approval_id, False, body, p)

    @app.post(f"{API_PREFIX}/approvals/{{approval_id}}/compensate", tags=["approvals"])
    def compensate(approval_id: str, p: Principal = Depends(need("tools:approve"))):
        try:
            return rt.tools.compensate(p, approval_id)
        except ToolError as e:
            raise HTTPException(409 if e.code == "not_compensable" else 403, e.code)

    # ------------------------------------------------------------------ audit
    @app.get(f"{API_PREFIX}/audit", tags=["audit"])
    def audit(limit: int = 100, event_prefix: str | None = None, p: Principal = Depends(need("audit:read"))):
        return {"events": rt.store.audit_log(p.tenant_id, min(limit, 500), event_prefix)}

    @app.get(f"{API_PREFIX}/ops/budget", tags=["audit"], summary="Cost/latency/error budget status")
    def budget(p: Principal = Depends(need("ops:read"))):
        return {"alerts": budget_alerts(rt.metrics, s), "p95_latency_ms": round(rt.metrics.p95_latency(), 1),
                "tokens_used_today": rt.store.tokens_used_today(p.tenant_id), "tenant_budget": s.tenant_daily_token_budget}

    if rt.pack.spec.name == "enterprisex":
        register_enterprisex_routes(app, rt, principal, need)

    return app


def app_factory() -> FastAPI:  # uvicorn --factory engine.api:app_factory
    rt = build_runtime(Settings.from_env())
    if rt.settings.env == "dev":
        from .synth import load_dataset
        load_dataset(rt)
    return create_app(runtime=rt)
