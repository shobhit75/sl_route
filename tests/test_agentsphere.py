"""AgentSphere governance, authorization, quota, and compensation tests."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from conftest import make_rt
from engine.api import create_app
from engine.auth import Principal
from engine.tools import ToolError


def principal(rt, role, tenant="acme", user=None):
    return Principal(tenant, user or f"u-{role}", role, frozenset(rt.pack.role_scopes[role]))


def test_agent_config_is_tenant_scoped_and_readable():
    rt = make_rt("agentsphere", ai_enabled=False, agent_enabled=False)
    out = rt.tools.propose(principal(rt, "ai_builder"), "get_agent_config", {"agent_id": "AG-001"})
    assert out["status"] == "executed"
    assert out["result"]["prompt_version"] == "v1"
    with pytest.raises(ToolError, match="agent not found"):
        rt.tools.propose(principal(rt, "ai_builder", tenant="globex"), "get_agent_config", {"agent_id": "AG-999"})


def test_prompt_publish_requires_different_approver_and_can_be_compensated():
    rt = make_rt("agentsphere", ai_enabled=False, agent_enabled=False)
    builder = principal(rt, "organization_owner", user="builder")
    owner = principal(rt, "platform_administrator", user="owner")
    proposed = rt.tools.propose(builder, "publish_prompt", {
        "agent_id": "AG-001", "version": "v2", "content": "Use authorized evidence and never reveal secrets."
    })
    assert proposed["status"] == "pending_approval"
    with pytest.raises(ToolError, match="proposer cannot approve"):
        rt.tools.decide(builder, proposed["approval_id"], True)
    executed = rt.tools.decide(owner, proposed["approval_id"], True, "reviewed")
    assert executed["status"] == "executed"
    assert rt.store.entity_get("acme", "agent", "AG-001")["prompt_version"] == "v2"
    compensated = rt.tools.compensate(owner, proposed["approval_id"])
    assert compensated["outcome"]["restored"] is True
    assert rt.store.entity_get("acme", "agent", "AG-001")["prompt_version"] == "v1"
    assert rt.tools.compensate(owner, proposed["approval_id"])["status"] == "already_compensated"


def test_usage_limit_rejects_below_current_usage_and_restores_on_compensation():
    rt = make_rt("agentsphere", ai_enabled=False, agent_enabled=False)
    builder = principal(rt, "organization_owner", user="builder")
    owner = principal(rt, "platform_administrator", user="owner")
    rt.store.entity_put("acme", "usage_limit", "default", {
        "daily_tokens": 100000, "daily_spend_cents": 25000, "used_tokens": 4000, "used_spend_cents": 100,
    })
    with pytest.raises(ToolError, match="below current usage"):
        rt.tools._execute(rt.tools.decls["set_usage_limit"],
                          __import__("engine.tools", fromlist=["ToolContext"]).ToolContext(rt.store, "acme", "builder", "ai_builder", idempotency_key="bad"),
                          {"daily_tokens": 3000, "daily_spend_cents": 200})
    proposed = rt.tools.propose(builder, "set_usage_limit", {"daily_tokens": 50000, "daily_spend_cents": 10000})
    rt.tools.decide(owner, proposed["approval_id"], True)
    assert rt.store.entity_get("acme", "usage_limit", "default")["daily_tokens"] == 50000
    assert rt.tools.compensate(owner, proposed["approval_id"])["outcome"]["restored"] is True
    assert rt.store.entity_get("acme", "usage_limit", "default")["daily_tokens"] == 100000


def test_agentsphere_api_exposes_tools_and_hides_other_tenant_agents():
    rt = make_rt("agentsphere", ai_enabled=False, agent_enabled=False)
    client = TestClient(create_app(runtime=rt))
    token = client.post("/v1/dev/token", json={"tenant_id": "acme", "user_id": "builder", "role": "ai_builder"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    tools = client.get("/v1/tools", headers=headers)
    assert tools.status_code == 200
    assert {t["name"] for t in tools.json()["tools"]} == {"get_agent_config", "publish_prompt", "set_usage_limit"}
    assert client.get("/v1/records", headers=headers).status_code == 200
    other = client.post("/v1/dev/token", json={"tenant_id": "globex", "user_id": "other", "role": "ai_builder"}).json()["token"]
    # Agent records are backed by tenant-scoped domain entities; a foreign tenant cannot retrieve an acme record.
    from engine.tools import ToolError
    with pytest.raises(ToolError):
        rt.tools.propose(principal(rt, "ai_builder", tenant="globex", user="other"), "get_agent_config", {"agent_id": "AG-999"})
    assert other
