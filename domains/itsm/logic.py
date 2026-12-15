"""ITSM domain logic: ticket-linked access resets, exactly-once with re-lock compensation."""
from __future__ import annotations

from engine.tools import ToolError

TENANTS = ["acme", "globex"]
SEED = {"TCK-9001": {"status": "open", "user_locked": True}, "TCK-9002": {"status": "resolved", "user_locked": False}}


def setup(store) -> None:
    store.entity_seed(TENANTS, "ticket", SEED)


def get_ticket_status(ctx, args: dict) -> dict:
    t = ctx.store.entity_get(ctx.tenant_id, "ticket", args["ticket_id"])
    if not t:
        raise ToolError("not_found", "ticket not found")
    return {"ticket_id": args["ticket_id"], "status": t["status"], "user_locked": t["user_locked"]}


def reset_user_access(ctx, args: dict) -> dict:
    with ctx.store.tx():
        t = ctx.store.entity_get(ctx.tenant_id, "ticket", args["ticket_id"])
        if not t:
            raise ToolError("not_found", "ticket not found")
        if not t["user_locked"] or t["status"] != "open":
            raise ToolError("nothing_to_reset", "the account is not locked on an open ticket")
        t["user_locked"] = False
        ctx.store.entity_put(ctx.tenant_id, "ticket", args["ticket_id"], t)
        aid = ctx.store.record_action(ctx.tenant_id, "reset_user_access", args, {"ticket_id": args["ticket_id"]}, ctx.user_id, action_id="act-RS-" + ctx.idempotency_key)
        return {"ticket_id": args["ticket_id"], "user_locked": False, "action_id": aid}


def relock_user(ctx, args: dict, result: dict) -> dict:
    with ctx.store.tx():
        t = ctx.store.entity_get(ctx.tenant_id, "ticket", args["ticket_id"])
        if t and not t["user_locked"] and ctx.store.cancel_action(ctx.tenant_id, result["action_id"]):
            t["user_locked"] = True
            ctx.store.entity_put(ctx.tenant_id, "ticket", args["ticket_id"], t)
            return {"relocked": True}
        return {"relocked": False}


TOOLS = {"get_ticket_status": get_ticket_status, "reset_user_access": reset_user_access}
COMPENSATORS = {"reset_user_access": relock_user}


def ai_logic(question: str, evidence: list[dict]) -> dict:
    sla = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") == "P1 response time"]
    verified = []
    if sla:
        fastest = min(sla, key=lambda a: a["n"])
        verified.append(f"Fastest P1 response target among matches: {fastest['subject']} at {fastest['n']} minutes")
    return {"verified": verified}
