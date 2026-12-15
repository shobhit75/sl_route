"""Healthcare domain logic: slot inventory with exactly-once booking."""
from __future__ import annotations

from engine.tools import ToolError

TENANTS = ["acme", "globex"]
SEED = {"DEP-CARDIOLOGY": {"open_slots": ["09:00", "09:30", "10:00"], "booked": []},
        "DEP-PEDIATRICS": {"open_slots": ["08:00", "08:20"], "booked": []}}


def setup(store) -> None:
    store.entity_seed(TENANTS, "department", SEED)


def get_open_slots(ctx, args: dict) -> dict:
    d = ctx.store.entity_get(ctx.tenant_id, "department", args["department_id"])
    if not d:
        raise ToolError("not_found", "department not found")
    return {"department_id": args["department_id"], "open_slots": len(d["open_slots"]), "next_slot": d["open_slots"][0] if d["open_slots"] else "none"}


def book_appointment(ctx, args: dict) -> dict:
    with ctx.store.tx():
        d = ctx.store.entity_get(ctx.tenant_id, "department", args["department_id"])
        if not d:
            raise ToolError("not_found", "department not found")
        if args["slot"] not in d["open_slots"]:
            raise ToolError("slot_unavailable", "slot is not open")  # double-booking is impossible: slot is removed atomically
        d["open_slots"].remove(args["slot"])
        d["booked"].append(args["slot"])
        ctx.store.entity_put(ctx.tenant_id, "department", args["department_id"], d)
        bid = "BK-" + ctx.idempotency_key
        aid = ctx.store.record_action(ctx.tenant_id, "book_appointment", args, {"booking_id": bid, "slot": args["slot"]}, ctx.user_id, action_id="act-" + bid)
        return {"booking_id": bid, "slot": args["slot"], "action_id": aid}


def free_slot(ctx, args: dict, result: dict) -> dict:
    """Compensator: cancelling a booking returns exactly one slot."""
    with ctx.store.tx():
        d = ctx.store.entity_get(ctx.tenant_id, "department", args["department_id"])
        if d and args["slot"] in d["booked"]:
            d["booked"].remove(args["slot"])
            d["open_slots"].append(args["slot"])
            d["open_slots"].sort()
            ctx.store.entity_put(ctx.tenant_id, "department", args["department_id"], d)
        return {"cancelled": ctx.store.cancel_action(ctx.tenant_id, result["action_id"])}


TOOLS = {"get_open_slots": get_open_slots, "book_appointment": book_appointment}
COMPENSATORS = {"book_appointment": free_slot}


def ai_logic(question: str, evidence: list[dict]) -> dict:
    waits = [e["attrs"] for e in evidence if e.get("attrs", {}).get("metric") == "maximum triage wait"]
    verified = []
    if waits:
        w = max(waits, key=lambda a: a["n"])
        verified.append(f"Longest permitted triage wait among matches: {w['subject']} at {w['n']} minutes")
    return {"verified": verified}
