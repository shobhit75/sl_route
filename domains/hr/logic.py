"""HR domain logic: leave ledger with exactly-once deduction and restoration."""
from __future__ import annotations

from engine.tools import ToolError

TENANTS = ["acme", "globex"]
SEED = {"EMP-001": {"leave_balance_days": 12}, "EMP-002": {"leave_balance_days": 2}}


def setup(store) -> None:
    store.entity_seed(TENANTS, "employee", SEED)


def get_leave_balance(ctx, args: dict) -> dict:
    e = ctx.store.entity_get(ctx.tenant_id, "employee", args["employee_id"])
    if not e:
        raise ToolError("not_found", "employee not found")
    return {"employee_id": args["employee_id"], "leave_balance_days": e["leave_balance_days"]}


def submit_leave_request(ctx, args: dict) -> dict:
    with ctx.store.tx():
        e = ctx.store.entity_get(ctx.tenant_id, "employee", args["employee_id"])
        if not e:
            raise ToolError("not_found", "employee not found")
        if args["days"] > e["leave_balance_days"]:
            raise ToolError("insufficient_balance", "not enough leave days")
        e["leave_balance_days"] -= args["days"]
        ctx.store.entity_put(ctx.tenant_id, "employee", args["employee_id"], e)
        rid = "LV-" + ctx.idempotency_key
        aid = ctx.store.record_action(ctx.tenant_id, "submit_leave_request", args, {"request_id": rid}, ctx.user_id, action_id="act-" + rid)
        return {"request_id": rid, "remaining_days": e["leave_balance_days"], "action_id": aid}


def restore_leave(ctx, args: dict, result: dict) -> dict:
    with ctx.store.tx():
        if not ctx.store.cancel_action(ctx.tenant_id, result["action_id"]):
            return {"restored": 0}
        e = ctx.store.entity_get(ctx.tenant_id, "employee", args["employee_id"])
        e["leave_balance_days"] += args["days"]
        ctx.store.entity_put(ctx.tenant_id, "employee", args["employee_id"], e)
        return {"restored": args["days"]}


TOOLS = {"get_leave_balance": get_leave_balance, "submit_leave_request": submit_leave_request}
COMPENSATORS = {"submit_leave_request": restore_leave}


def ai_logic(question: str, evidence: list[dict]) -> dict:
    leave = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") == "annual leave allowance"]
    verified = []
    if leave:
        verified.append(f"Average annual leave across {len(leave)} matched team(s): {sum(a['n'] for a in leave) / len(leave):.1f} days")
    return {"verified": verified}
