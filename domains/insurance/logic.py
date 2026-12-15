"""Insurance domain logic: claim state machine with at-most-once payout."""
from __future__ import annotations

from engine.tools import ToolError

TENANTS = ["acme", "globex"]
SEED = {"CLM-7001": {"status": "assessed", "claimed_cents": 50000}, "CLM-7002": {"status": "filed", "claimed_cents": 9000}}


def setup(store) -> None:
    store.entity_seed(TENANTS, "claim", SEED)


def get_claim_status(ctx, args: dict) -> dict:
    c = ctx.store.entity_get(ctx.tenant_id, "claim", args["claim_id"])
    if not c:
        raise ToolError("not_found", "claim not found")
    return {"claim_id": args["claim_id"], "status": c["status"], "claimed_cents": c["claimed_cents"]}


def approve_claim_payout(ctx, args: dict) -> dict:
    with ctx.store.tx():
        c = ctx.store.entity_get(ctx.tenant_id, "claim", args["claim_id"])
        if not c:
            raise ToolError("not_found", "claim not found")
        if c["status"] != "assessed":
            raise ToolError("not_payable", "only assessed, unpaid claims can be paid")
        if args["amount_cents"] > c["claimed_cents"]:
            raise ToolError("amount_exceeds_claim", "payout exceeds claimed amount")
        c["status"] = "paid"
        ctx.store.entity_put(ctx.tenant_id, "claim", args["claim_id"], c)
        pid = "PAY-" + ctx.idempotency_key
        aid = ctx.store.record_action(ctx.tenant_id, "approve_claim_payout", args, {"payout_id": pid}, ctx.user_id, action_id="act-" + pid)
        return {"payout_id": pid, "amount_cents": args["amount_cents"], "action_id": aid}


def void_payout(ctx, args: dict, result: dict) -> dict:
    with ctx.store.tx():
        c = ctx.store.entity_get(ctx.tenant_id, "claim", args["claim_id"])
        if c and c["status"] == "paid" and ctx.store.cancel_action(ctx.tenant_id, result["action_id"]):
            c["status"] = "assessed"
            ctx.store.entity_put(ctx.tenant_id, "claim", args["claim_id"], c)
            return {"voided": True}
        return {"voided": False}


TOOLS = {"get_claim_status": get_claim_status, "approve_claim_payout": approve_claim_payout}
COMPENSATORS = {"approve_claim_payout": void_payout}


def ai_logic(question: str, evidence: list[dict]) -> dict:
    ded = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") == "standard deductible"]
    lim = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") == "coverage limit"]
    verified = []
    for d in ded:
        for l in lim:
            if d["subject"] == l["subject"]:
                verified.append(f"{d['subject']}: maximum net payout per claim = {l['n'] - d['n']} USD (limit {l['n']} minus deductible {d['n']})")
    return {"verified": verified}
