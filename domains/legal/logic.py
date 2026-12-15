"""Legal domain logic: contract state machine; signature is sent at most once, withdrawal is compensating."""
from __future__ import annotations

from engine.tools import ToolError

TENANTS = ["acme", "globex"]
SEED = {"CTR-3001": {"status": "draft", "version": 2}, "CTR-3002": {"status": "signed", "version": 5}}


def setup(store) -> None:
    store.entity_seed(TENANTS, "contract", SEED)


def get_contract_status(ctx, args: dict) -> dict:
    c = ctx.store.entity_get(ctx.tenant_id, "contract", args["contract_id"])
    if not c:
        raise ToolError("not_found", "contract not found")
    return {"contract_id": args["contract_id"], "status": c["status"], "version": c["version"]}


def send_for_signature(ctx, args: dict) -> dict:
    with ctx.store.tx():
        c = ctx.store.entity_get(ctx.tenant_id, "contract", args["contract_id"])
        if not c:
            raise ToolError("not_found", "contract not found")
        if c["status"] != "draft":
            raise ToolError("not_sendable", "only draft contracts can be sent")
        c["status"] = "sent"
        ctx.store.entity_put(ctx.tenant_id, "contract", args["contract_id"], c)
        eid = "ENV-" + ctx.idempotency_key
        aid = ctx.store.record_action(ctx.tenant_id, "send_for_signature", args, {"envelope_id": eid}, ctx.user_id, action_id="act-" + eid)
        return {"envelope_id": eid, "status": "sent", "action_id": aid}


def withdraw_signature(ctx, args: dict, result: dict) -> dict:
    with ctx.store.tx():
        c = ctx.store.entity_get(ctx.tenant_id, "contract", args["contract_id"])
        if c and c["status"] == "sent" and ctx.store.cancel_action(ctx.tenant_id, result["action_id"]):
            c["status"] = "draft"
            ctx.store.entity_put(ctx.tenant_id, "contract", args["contract_id"], c)
            return {"withdrawn": True}
        return {"withdrawn": False}


TOOLS = {"get_contract_status": get_contract_status, "send_for_signature": send_for_signature}
COMPENSATORS = {"send_for_signature": withdraw_signature}


def ai_logic(question: str, evidence: list[dict]) -> dict:
    notice = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") == "notice period"]
    verified = []
    if notice:
        n = max(notice, key=lambda a: a["n"])
        verified.append(f"Longest notice period among matches: {n['subject']} at {n['n']} days")
    return {"verified": verified}
