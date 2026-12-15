"""HTTP contract tests via FastAPI TestClient, for every domain."""
import json

import pytest
from fastapi.testclient import TestClient

from conftest import make_rt, role_with
from engine.api import create_app
from engine.synth import load_golden


def client_for(rt):
    return TestClient(create_app(runtime=rt))


def tok(c, rt, role, tenant="acme", user=None):
    r = c.post("/v1/dev/token", json={"tenant_id": tenant, "user_id": user or "u-" + role, "role": role})
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_health_ready_metrics(rt):
    c = client_for(rt)
    assert c.get("/healthz").json()["status"] == "ok"
    r = c.get("/readyz").json()
    assert r["status"] == "ready" and r["domain"] == rt.pack.spec.name
    assert "http_requests_total" in c.get("/metrics").text


def test_auth_required_and_correlation_id(rt):
    c = client_for(rt)
    r = c.post("/v1/ask", json={"question": "hi"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "missing_token" and r.headers["X-Correlation-ID"]
    r = c.post("/v1/ask", json={"question": "hi"}, headers={"Authorization": "Bearer junk", "X-Correlation-ID": "my-corr-123"})
    assert r.status_code == 401 and r.headers["X-Correlation-ID"] == "my-corr-123"


def test_validation_error_envelope_and_no_internals(rt):
    c = client_for(rt)
    h = tok(c, rt, rt.pack.spec.roles[0].name)
    r = c.post("/v1/ask", json={"question": ""}, headers=h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error" and "Traceback" not in r.text


def test_scope_enforcement_on_endpoints(rt):
    c = client_for(rt)
    low = next(r.name for r in rt.pack.spec.roles if "docs:write" not in r.scopes)
    h = tok(c, rt, low)
    doc = {"source_ref": "x", "title": "t", "text": "hello there", "access_roles": [low]}
    assert c.post("/v1/documents", json=doc, headers=h).status_code == 403
    assert c.get("/v1/audit", headers=h).status_code in (403,) or "audit:read" in rt.pack.role_scopes[low]
    no_approve = next(r.name for r in rt.pack.spec.roles if "tools:approve" not in r.scopes)
    assert c.get("/v1/approvals", headers=tok(c, rt, no_approve)).status_code == 403
    assert rt.store.audit_log("acme", event_prefix="authz.denied")


def test_ask_endpoint_grounded(rt):
    c = client_for(rt)
    g = next(x for x in load_golden(rt.pack) if x["type"] == "qa")
    r = c.post("/v1/ask", json={"question": g["question"]}, headers=tok(c, rt, g["role"]))
    body = r.json()
    assert r.status_code == 200 and g["expect_contains"] in body["answer"] and body["citations"] and body["correlation_id"] == r.headers["X-Correlation-ID"]


def test_ask_stream_sse_events(rt):
    c = client_for(rt)
    g = next(x for x in load_golden(rt.pack) if x["type"] == "qa")
    with c.stream("POST", "/v1/ask/stream", json={"question": g["question"]}, headers=tok(c, rt, g["role"])) as r:
        text = "".join(r.iter_text())
    events = [l[7:] for l in text.splitlines() if l.startswith("event: ")]
    assert events[0] == "meta" and "token" in events and events[-1] == "done"
    done = json.loads([l[6:] for l in text.splitlines() if l.startswith("data: ")][-1])
    assert g["expect_contains"] in done["answer"] and done["citations"]


def test_feedback_and_correction_recorded(rt):
    c = client_for(rt)
    h = tok(c, rt, rt.pack.spec.roles[0].name)
    r = c.post("/v1/feedback", json={"correlation_id": "abcdefgh12", "rating": -1, "correction": "value is wrong"}, headers=h)
    assert r.json() == {"recorded": True}
    assert rt.store.one("SELECT correction FROM feedback")["correction"] == "value is wrong"
    assert c.post("/v1/feedback", json={"correlation_id": "abcdefgh12", "rating": 5}, headers=h).status_code == 422


def test_document_lifecycle_over_api(rt):
    c = client_for(rt)
    admin = role_with(rt, "docs:write")
    h = tok(c, rt, admin)
    doc = {"source_ref": "api/doc1", "title": "Quibble", "text": "The quibblesnort value is 31.", "access_roles": [admin]}
    out = c.post("/v1/documents", json=doc, headers=h).json()
    assert out["status"] == "created"
    ask = lambda: c.post("/v1/ask", json={"question": "quibblesnort value"}, headers=h).json()
    assert not ask()["refused"]
    assert c.post(f"/v1/documents/{out['doc_id']}/revoke", headers=h).status_code == 200
    assert ask()["refused"]
    assert c.post("/v1/documents", json={**doc, "access_roles": ["nonexistent"]}, headers=h).status_code == 422
    assert c.delete(f"/v1/documents/{out['doc_id']}", headers=tok(c, rt, admin, tenant="globex")).status_code == 404


def test_tools_manifest_endpoint(rt):
    c = client_for(rt)
    role = role_with(rt, "tools:read")
    tools = c.get("/v1/tools", headers=tok(c, rt, role)).json()["tools"]
    assert tools and all("inputSchema" in t and "annotations" in t for t in tools)


def test_agent_run_approve_resume_and_idempotent_header(rt):
    c = client_for(rt)
    write = next(t for t in rt.pack.spec.tools if t.kind == "write")
    proposer = role_with(rt, "tools:write")
    approver = next(r.name for r in rt.pack.spec.roles if "tools:approve" in r.scopes and r.name != proposer)
    hp, ha = tok(c, rt, proposer, user="alice"), tok(c, rt, approver, user="bob")
    h = {**hp, "Idempotency-Key": "k-1"}
    a = c.post("/v1/agent/runs", json={"question": write.example}, headers=h).json()
    b = c.post("/v1/agent/runs", json={"question": write.example}, headers=h).json()
    assert a["status"] == "awaiting_approval" and b["run_id"] == a["run_id"] and b.get("idempotent_replay")
    assert c.post("/v1/agent/runs", json={"question": "something else entirely"}, headers=h).status_code == 409
    pend = c.get("/v1/approvals?status=pending", headers=ha).json()["approvals"]
    assert len(pend) == 1
    assert c.post(f"/v1/approvals/{a['approval_id']}/approve", json={}, headers=ha).json()["status"] == "executed"
    assert c.post(f"/v1/approvals/{a['approval_id']}/approve", json={}, headers=ha).json()["replayed"]
    assert c.post(f"/v1/agent/runs/{a['run_id']}/resume", headers=hp).json()["status"] == "succeeded"
    assert len(rt.store.list_actions("acme")) == 1
    other = tok(c, rt, proposer, tenant="globex", user="alice")
    assert c.get(f"/v1/agent/runs/{a['run_id']}", headers=other).status_code == 404
    assert any(e["event"].startswith("approval") for e in c.get("/v1/audit", headers=tok(c, rt, role_with(rt, "audit:read"))).json()["events"])


def test_rate_limit_returns_429(domain):
    rt = make_rt(domain, rate_limit_per_min=3)
    c = client_for(rt)
    h = tok(c, rt, rt.pack.spec.roles[0].name)
    codes = [c.get("/v1/records", headers=h).status_code for _ in range(5)]
    assert codes[:3] == [200] * 3 and codes[3:] == [429, 429]


def test_records_work_with_ai_and_agent_disabled(domain):
    rt = make_rt(domain, ai_enabled=False, agent_enabled=False)
    c = client_for(rt)
    h = tok(c, rt, rt.pack.spec.roles[0].name)
    assert c.get("/v1/records", headers=h).json()["records"]
    assert c.get("/v1/domain", headers=h).json()["flags"] == {"ai_enabled": False, "agent_enabled": False}


def test_prod_disables_dev_token(domain):
    from engine.config import Settings
    from engine.runtime import build_runtime
    s = Settings.from_env(env="prod", auth_secret="p" * 32, llm_provider="openai_compat", domain=domain,
                          domains_dir="domains", prompts_dir="prompts", prompt_env="prod")
    c = TestClient(create_app(runtime=build_runtime(s)))
    assert c.post("/v1/dev/token", json={"tenant_id": "a", "user_id": "b", "role": "x"}).status_code == 404
    assert "llm_api_key" not in json.dumps(c.get("/openapi.json").json())


def test_budget_endpoint_alerts(domain):
    rt = make_rt(domain, latency_budget_ms=0.0001)
    c = client_for(rt)
    g = next(x for x in load_golden(rt.pack) if x["type"] == "qa")
    c.post("/v1/ask", json={"question": g["question"]}, headers=tok(c, rt, g["role"]))
    role = role_with(rt, "ops:read")
    out = c.get("/v1/ops/budget", headers=tok(c, rt, role)).json()
    assert any(a["alert"] == "llm_p95_latency_ms" for a in out["alerts"]) and out["tokens_used_today"] > 0
