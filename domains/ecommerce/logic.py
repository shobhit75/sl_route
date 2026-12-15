"""E-commerce domain logic: order state machine with at-most-once refunds."""
from __future__ import annotations

from engine.tools import ToolError

TENANTS = ["acme", "globex"]
SEED = {"ORD-1001": {"status": "delivered", "total_cents": 8000}, "ORD-1002": {"status": "placed", "total_cents": 3000}}


def setup(store) -> None:
    store.entity_seed(TENANTS, "order", SEED)


def get_order_status(ctx, args: dict) -> dict:
    o = ctx.store.entity_get(ctx.tenant_id, "order", args["order_id"])
    if not o:
        raise ToolError("not_found", "order not found")
    return {"order_id": args["order_id"], "status": o["status"], "total_cents": o["total_cents"]}


def issue_refund(ctx, args: dict) -> dict:
    with ctx.store.tx():
        o = ctx.store.entity_get(ctx.tenant_id, "order", args["order_id"])
        if not o:
            raise ToolError("not_found", "order not found")
        if o["status"] != "delivered":
            raise ToolError("not_refundable", "only delivered, unrefunded orders can be refunded")
        if args["amount_cents"] > o["total_cents"]:
            raise ToolError("amount_exceeds_total", "refund exceeds order total")
        o["status"] = "refunded"
        ctx.store.entity_put(ctx.tenant_id, "order", args["order_id"], o)
        rid = "RF-" + ctx.idempotency_key
        aid = ctx.store.record_action(ctx.tenant_id, "issue_refund", args, {"refund_id": rid}, ctx.user_id, action_id="act-" + rid)
        return {"refund_id": rid, "amount_cents": args["amount_cents"], "action_id": aid}


def undo_refund(ctx, args: dict, result: dict) -> dict:
    with ctx.store.tx():
        o = ctx.store.entity_get(ctx.tenant_id, "order", args["order_id"])
        if o and o["status"] == "refunded":
            o["status"] = "delivered"
            ctx.store.entity_put(ctx.tenant_id, "order", args["order_id"], o)
        return {"cancelled": ctx.store.cancel_action(ctx.tenant_id, result["action_id"])}


TOOLS = {"get_order_status": get_order_status, "issue_refund": issue_refund}
COMPENSATORS = {"issue_refund": undo_refund}


def ai_logic(question: str, evidence: list[dict]) -> dict:
    wins = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") == "return window"]
    verified = []
    if wins:
        w = min(wins, key=lambda a: a["n"])
        verified.append(f"Shortest return window among matches: {w['subject']} at {w['n']} days")
    return {"verified": verified}
