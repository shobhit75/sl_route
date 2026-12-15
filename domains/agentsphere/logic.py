"""AgentSphere domain logic: tenant-safe agent governance and reversible configuration changes."""
from __future__ import annotations

from engine.tools import ToolError

TENANTS = ["acme", "globex"]
AGENTS = {
    "AG-001": {
        "name": "Support Copilot",
        "status": "active",
        "prompt_version": "v1",
        "tool_allowlist": ["search_knowledge", "create_ticket"],
        "daily_token_limit": 50000,
    },
    "AG-002": {
        "name": "Finance Analyst",
        "status": "draft",
        "prompt_version": "v1",
        "tool_allowlist": ["search_knowledge"],
        "daily_token_limit": 25000,
    },
}


def setup(store) -> None:
    for tenant in TENANTS:
        store.entity_seed([tenant], "agent", AGENTS)
        store.entity_seed([tenant], "usage_limit", {
            "default": {
                "daily_tokens": 100000,
                "daily_spend_cents": 25000,
                "used_tokens": 0,
                "used_spend_cents": 0,
            }
        })
        store.entity_seed([tenant], "prompt", {
            "AG-001:v1": {"agent_id": "AG-001", "version": "v1", "content": "Answer using authorized knowledge only.", "status": "published"},
            "AG-002:v1": {"agent_id": "AG-002", "version": "v1", "content": "Analyze authorized records and cite evidence.", "status": "published"},
        })


def get_agent_config(ctx, args: dict) -> dict:
    agent = ctx.store.entity_get(ctx.tenant_id, "agent", args["agent_id"])
    if not agent:
        raise ToolError("not_found", "agent not found")
    return {"agent_id": args["agent_id"], **{k: agent[k] for k in ("status", "prompt_version", "tool_allowlist", "daily_token_limit")}}


def publish_prompt(ctx, args: dict) -> dict:
    with ctx.store.tx():
        agent = ctx.store.entity_get(ctx.tenant_id, "agent", args["agent_id"])
        if not agent:
            raise ToolError("not_found", "agent not found")
        key = f"{args['agent_id']}:{args['version']}"
        previous = ctx.store.entity_get(ctx.tenant_id, "prompt", key)
        if previous and previous.get("status") == "published":
            raise ToolError("already_published", "prompt version is already published")
        prompt = {"agent_id": args["agent_id"], "version": args["version"], "content": args["content"], "status": "published"}
        ctx.store.entity_put(ctx.tenant_id, "prompt", key, prompt)
        old_agent = dict(agent)
        agent["prompt_version"] = args["version"]
        ctx.store.entity_put(ctx.tenant_id, "agent", args["agent_id"], agent)
        result = {"agent_id": args["agent_id"], "version": args["version"], "status": "published"}
        aid = ctx.store.record_action(ctx.tenant_id, "publish_prompt", args, {**result, "previous_agent": old_agent, "previous_prompt": previous}, ctx.user_id, action_id="act-PR-" + ctx.idempotency_key)
        ctx.store.entity_put(ctx.tenant_id, "compensation", aid, {"previous_agent": old_agent, "previous_prompt": previous})
        return {**result, "action_id": aid}


def compensate_publish_prompt(ctx, args: dict, result: dict) -> dict:
    with ctx.store.tx():
        agent = ctx.store.entity_get(ctx.tenant_id, "agent", args["agent_id"])
        if not agent or not ctx.store.cancel_action(ctx.tenant_id, result["action_id"]):
            return {"restored": False}
        snapshot = ctx.store.entity_get(ctx.tenant_id, "compensation", result["action_id"]) or {}
        previous_agent = snapshot.get("previous_agent")
        previous_prompt = snapshot.get("previous_prompt")
        if previous_agent:
            ctx.store.entity_put(ctx.tenant_id, "agent", args["agent_id"], previous_agent)
        if previous_prompt:
            ctx.store.entity_put(ctx.tenant_id, "prompt", f"{args['agent_id']}:{args['version']}", previous_prompt)
        ctx.store.entity_put(ctx.tenant_id, "compensation", result["action_id"], {"restored": True})
        return {"restored": True}


def set_usage_limit(ctx, args: dict) -> dict:
    with ctx.store.tx():
        current = ctx.store.entity_get(ctx.tenant_id, "usage_limit", "default")
        if not current:
            raise ToolError("not_found", "usage limit not found")
        if args["daily_tokens"] < current["used_tokens"] or args["daily_spend_cents"] < current["used_spend_cents"]:
            raise ToolError("below_current_usage", "new limits cannot be below current usage")
        previous = dict(current)
        current.update({"daily_tokens": args["daily_tokens"], "daily_spend_cents": args["daily_spend_cents"]})
        ctx.store.entity_put(ctx.tenant_id, "usage_limit", "default", current)
        result = {"daily_tokens": current["daily_tokens"], "daily_spend_cents": current["daily_spend_cents"], "status": "updated"}
        aid = ctx.store.record_action(ctx.tenant_id, "set_usage_limit", args, {**result, "previous": previous}, ctx.user_id, action_id="act-LM-" + ctx.idempotency_key)
        ctx.store.entity_put(ctx.tenant_id, "compensation", aid, {"previous": previous})
        return {**result, "action_id": aid}


def compensate_usage_limit(ctx, args: dict, result: dict) -> dict:
    with ctx.store.tx():
        if not ctx.store.cancel_action(ctx.tenant_id, result["action_id"]):
            return {"restored": False}
        snapshot = ctx.store.entity_get(ctx.tenant_id, "compensation", result["action_id"]) or {}
        previous = snapshot.get("previous")
        if previous:
            ctx.store.entity_put(ctx.tenant_id, "usage_limit", "default", previous)
            ctx.store.entity_put(ctx.tenant_id, "compensation", result["action_id"], {"restored": True})
            return {"restored": True}
        return {"restored": False}


TOOLS = {
    "get_agent_config": get_agent_config,
    "publish_prompt": publish_prompt,
    "set_usage_limit": set_usage_limit,
}
COMPENSATORS = {"publish_prompt": compensate_publish_prompt, "set_usage_limit": compensate_usage_limit}


def ai_logic(question: str, evidence: list[dict]) -> dict:
    policies = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") in {"maximum agent steps", "execution trace retention", "human approval threshold"}]
    return {"verified": [f"Found {len(policies)} matching AgentSphere governance policy record(s)."] if policies else []}
