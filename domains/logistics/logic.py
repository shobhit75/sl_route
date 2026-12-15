"""RouteSphere logistics workflows for the shared domain-pack engine.

The pack deliberately uses synthetic records and the shared SQLite entity store.
Writes are invoked only after the shared approval gateway approves them.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone

from engine.tools import ToolError

TENANTS = ["acme", "globex"]

SHIPMENTS = {
    "SHP-5001": {
        "status": "in_transit", "hub": "Indore", "origin": "Indore", "destination": "Bhopal",
        "weight_kg": 1200, "vehicle_id": "VEH-1001", "driver_id": "DRV-101", "customer_id": "CUST-301",
        "current_position": {"lat": 22.7196, "lon": 75.8577}, "current_position_at": "2026-12-15T08:00:00Z", "speed_kph": 48,
        "eta": "2026-12-15T09:30:00Z", "stops": [
            {"id": "STOP-1", "name": "Bhopal DC", "lat": 23.2599, "lon": 77.4126, "sequence": 1}
        ], "warehouse_status": "loaded", "proof_ref": None,
    },
    "SHP-5002": {
        "status": "delivered", "hub": "Mumbai", "origin": "Mumbai", "destination": "Pune",
        "weight_kg": 800, "vehicle_id": "VEH-1002", "driver_id": "DRV-102", "customer_id": "CUST-302",
        "current_position": {"lat": 18.5204, "lon": 73.8567}, "current_position_at": "2026-12-14T11:00:00Z", "speed_kph": 0,
        "eta": "2026-12-14T12:00:00Z", "stops": [], "warehouse_status": "released",
        "proof_ref": "POD-DEMO-5002",
    },
    "SHP-5003": {
        "status": "ready", "hub": "Delhi", "origin": "Delhi", "destination": "Jaipur",
        "weight_kg": 2400, "vehicle_id": None, "driver_id": None, "customer_id": "CUST-301",
        "current_position": {"lat": 28.6139, "lon": 77.2090}, "current_position_at": "2026-12-15T08:00:00Z", "speed_kph": 0,
        "eta": "2026-12-16T14:00:00Z", "stops": [
            {"id": "STOP-3", "name": "Jaipur DC", "lat": 26.9124, "lon": 75.7873, "sequence": 1}
        ], "warehouse_status": "ready", "proof_ref": None,
    },
}
VEHICLES = {
    "VEH-1001": {"status": "active", "capacity_kg": 5000, "registration": "DEMO-01", "location": "Indore", "odometer_km": 18400, "maintenance_due_km": 20000},
    "VEH-1002": {"status": "active", "capacity_kg": 3500, "registration": "DEMO-02", "location": "Mumbai", "odometer_km": 9200, "maintenance_due_km": 15000},
    "VEH-1003": {"status": "available", "capacity_kg": 8000, "registration": "DEMO-03", "location": "Delhi", "odometer_km": 4200, "maintenance_due_km": 18000},
}
DRIVERS = {
    "DRV-101": {"status": "on_duty", "name": "Demo Driver A", "vehicle_id": "VEH-1001"},
    "DRV-102": {"status": "off_duty", "name": "Demo Driver B", "vehicle_id": "VEH-1002"},
    "DRV-103": {"status": "available", "name": "Demo Driver C", "vehicle_id": None},
}
DELIVERY_PROOFS = {
    "POD-DEMO-5001": {"shipment_id": "SHP-5001", "status": "stored"},
    "POD-DEMO-5002": {"shipment_id": "SHP-5002", "status": "stored"},
}


def setup(store) -> None:
    """Seed deterministic demo fixtures without overwriting persisted user changes."""
    store.entity_seed(TENANTS, "shipment", SHIPMENTS)
    store.entity_seed(TENANTS, "vehicle", VEHICLES)
    store.entity_seed(TENANTS, "driver", DRIVERS)
    store.entity_seed(TENANTS, "delivery_proof", DELIVERY_PROOFS)


def _entity(ctx, kind: str, entity_id: str) -> dict:
    value = ctx.store.entity_get(ctx.tenant_id, kind, entity_id)
    if value is None:
        raise ToolError("not_found", f"{kind} not found")
    return value


def _check_shipment_scope(ctx, shipment: dict) -> None:
    """Enforce record ownership in addition to tenant-level gateway filtering."""
    if ctx.role == "driver" and shipment.get("driver_id") != ctx.user_id:
        raise ToolError("forbidden", "driver may only access assigned shipments")
    if ctx.role == "customer" and shipment.get("customer_id") != ctx.user_id:
        raise ToolError("forbidden", "customer may only access their own shipments")


def _all(ctx, kind: str) -> list[dict]:
    rows = ctx.store.query(
        "SELECT id, data FROM domain_entities WHERE tenant_id=? AND etype=? ORDER BY id",
        (ctx.tenant_id, kind),
    )
    return [{"id": r["id"], **json.loads(r["data"])} for r in rows]


def _action(ctx, tool: str, args: dict, previous: dict | None = None, after: dict | None = None) -> str:
    snapshots = dict(previous or {})
    if after is not None:
        snapshots["_after"] = after
    return ctx.store.record_action(
        ctx.tenant_id, tool, args, {"previous": snapshots} if snapshots else {},
        ctx.user_id, action_id="act-" + (ctx.idempotency_key or "no-key"),
    )


def _timestamp(value: str, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise ToolError("invalid_timestamp", f"{field} must be a valid ISO-8601 timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ToolError("invalid_timestamp", f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _utc_text(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def track_shipment(ctx, args: dict) -> dict:
    s = _entity(ctx, "shipment", args["shipment_id"])
    _check_shipment_scope(ctx, s)
    return {"shipment_id": args["shipment_id"], "status": s["status"], "hub": s["hub"],
            "origin": s["origin"], "destination": s["destination"], "vehicle_id": s.get("vehicle_id"),
            "driver_id": s.get("driver_id"), "eta": s.get("eta"),
            "current_position": s.get("current_position", {})}


def list_shipments(ctx, args: dict) -> dict:
    rows = _all(ctx, "shipment")
    if ctx.role == "driver":
        rows = [s for s in rows if s.get("driver_id") == ctx.user_id]
    elif ctx.role == "customer":
        rows = [s for s in rows if s.get("customer_id") == ctx.user_id]
    status = args.get("status")
    if status:
        rows = [s for s in rows if s.get("status") == status]
    return {"shipments": [{"shipment_id": s["id"], "status": s["status"], "origin": s["origin"],
                           "destination": s["destination"], "hub": s["hub"], "eta": s.get("eta")}
                          for s in rows[:50]]}


def fleet_status(ctx, args: dict) -> dict:
    if ctx.role in {"customer", "customer_service"}:
        raise ToolError("forbidden", "role cannot access fleet-wide operations")
    vehicles = _all(ctx, "vehicle")
    drivers = _all(ctx, "driver")
    shipments = _all(ctx, "shipment")
    return {"vehicles": [{"vehicle_id": v["id"], "status": v["status"], "capacity_kg": v["capacity_kg"],
                           "location": v["location"], "maintenance_due_km": v["maintenance_due_km"]}
                          for v in vehicles[:50]],
            "available_vehicles": sum(v["status"] == "available" for v in vehicles),
            "available_drivers": sum(d["status"] == "available" for d in drivers),
            "shipments_in_transit": sum(s["status"] == "in_transit" for s in shipments)}


def get_eta(ctx, args: dict) -> dict:
    s = _entity(ctx, "shipment", args["shipment_id"])
    _check_shipment_scope(ctx, s)
    return {"shipment_id": args["shipment_id"], "status": s["status"], "eta": s["eta"],
            "basis": "synthetic dispatch estimate; not a live traffic feed"}


def _distance_km(a: dict, b: dict) -> float:
    """Haversine distance; route sequencing is a deterministic demo heuristic, not a maps API."""
    rad = math.pi / 180
    lat1, lat2 = a["lat"] * rad, b["lat"] * rad
    dlat, dlon = (b["lat"] - a["lat"]) * rad, (b["lon"] - a["lon"]) * rad
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(h)))


def optimize_route(ctx, args: dict) -> dict:
    s = _entity(ctx, "shipment", args["shipment_id"])
    _check_shipment_scope(ctx, s)
    current = s.get("current_position")
    stops = [dict(x) for x in s.get("stops", [])]
    if not current or not stops:
        return {"shipment_id": args["shipment_id"], "stops": [], "distance_km": 0.0,
                "method": "nearest-neighbour; synthetic coordinates"}
    ordered, remaining, total = [], stops[:], 0.0
    while remaining:
        nxt = min(remaining, key=lambda x: _distance_km(current, x))
        total += _distance_km(current, nxt)
        ordered.append(nxt)
        current = nxt
        remaining.remove(nxt)
    return {"shipment_id": args["shipment_id"], "stops": ordered, "distance_km": round(total, 1),
            "method": "nearest-neighbour; synthetic coordinates; ignores live traffic and time windows"}


def create_shipment(ctx, args: dict) -> dict:
    sid = args["shipment_id"]
    with ctx.store.tx():
        if ctx.store.entity_get(ctx.tenant_id, "shipment", sid):
            raise ToolError("already_exists", "shipment id already exists")
        s = {"status": "ready", "hub": args["origin"], "origin": args["origin"],
             "destination": args["destination"], "weight_kg": args["weight_kg"], "vehicle_id": None,
             "driver_id": None, "current_position": {"lat": 0.0, "lon": 0.0}, "speed_kph": 0,
             "eta": None, "stops": [], "warehouse_status": "awaiting_pickup", "proof_ref": None}
        ctx.store.entity_put(ctx.tenant_id, "shipment", sid, s)
        aid = _action(ctx, "create_shipment", args, {"created_entity": "shipment", "created_id": sid},
                      {"shipment": s})
    return {"shipment_id": sid, "status": "ready", "action_id": aid}


def assign_driver(ctx, args: dict) -> dict:
    sid, did = args["shipment_id"], args["driver_id"]
    with ctx.store.tx():
        s, d = _entity(ctx, "shipment", sid), _entity(ctx, "driver", did)
        if s["status"] != "ready":
            raise ToolError("shipment_not_assignable", "only ready shipments can be assigned")
        if d["status"] != "available":
            raise ToolError("driver_unavailable", "driver is not available")
        vehicle_id = args.get("vehicle_id") or d.get("vehicle_id")
        v = _entity(ctx, "vehicle", vehicle_id) if vehicle_id else None
        if not v or v["status"] != "available":
            raise ToolError("vehicle_unavailable", "an available vehicle is required")
        if v["capacity_kg"] < s["weight_kg"]:
            raise ToolError("capacity_exceeded", "vehicle capacity is below shipment weight")
        prev_s, prev_d, prev_v = dict(s), dict(d), dict(v)
        s.update({"driver_id": did, "vehicle_id": vehicle_id, "status": "assigned"})
        d.update({"status": "assigned", "vehicle_id": vehicle_id})
        v["status"] = "assigned"
        ctx.store.entity_put(ctx.tenant_id, "shipment", sid, s)
        ctx.store.entity_put(ctx.tenant_id, "driver", did, d)
        ctx.store.entity_put(ctx.tenant_id, "vehicle", vehicle_id, v)
        aid = _action(ctx, "assign_driver", args, {
            "shipment": prev_s, "driver": prev_d, "vehicle": prev_v,
            "_entity_ids": {"shipment": sid, "driver": did, "vehicle": vehicle_id},
        }, {"shipment": s, "driver": d, "vehicle": v})
    return {"shipment_id": sid, "driver_id": did, "vehicle_id": vehicle_id, "status": "assigned", "action_id": aid}


def dispatch_shipment(ctx, args: dict) -> dict:
    sid = args["shipment_id"]
    with ctx.store.tx():
        s = _entity(ctx, "shipment", sid)
        if s["status"] != "assigned":
            raise ToolError("shipment_not_dispatchable", "shipment must have an assigned driver and vehicle")
        prev = dict(s)
        s["status"] = "in_transit"
        ctx.store.entity_put(ctx.tenant_id, "shipment", sid, s)
        aid = _action(ctx, "dispatch_shipment", args, {"shipment": prev}, {"shipment": s})
    return {"shipment_id": sid, "status": "in_transit", "action_id": aid}


def reroute_shipment(ctx, args: dict) -> dict:
    sid = args["shipment_id"]
    with ctx.store.tx():
        s = _entity(ctx, "shipment", sid)
        if s["status"] != "in_transit":
            raise ToolError("not_reroutable", "only in-transit shipments can be rerouted")
        previous = dict(s)
        s["hub"] = args["new_hub"]
        if args.get("new_destination"):
            s["destination"] = args["new_destination"]
        ctx.store.entity_put(ctx.tenant_id, "shipment", sid, s)
        aid = _action(ctx, "reroute_shipment", args, {"shipment": previous}, {"shipment": s})
    return {"shipment_id": sid, "hub": s["hub"], "action_id": aid}


def record_gps_event(ctx, args: dict) -> dict:
    sid, eid = args["shipment_id"], args["event_id"]
    event_time = _timestamp(args["recorded_at"], "recorded_at")
    with ctx.store.tx():
        s = _entity(ctx, "shipment", sid)
        if ctx.user_id.startswith("DRV-") and s.get("driver_id") != ctx.user_id:
            raise ToolError("forbidden", "driver may only submit GPS events for assigned shipments")
        existing = ctx.store.entity_get(ctx.tenant_id, "gps_event", eid)
        if existing:
            if existing["shipment_id"] != sid:
                raise ToolError("event_id_conflict", "GPS event id is already used")
            if any(existing.get(k) != args[k] for k in ("lat", "lon", "speed_kph", "recorded_at")):
                raise ToolError("event_id_conflict", "GPS event id was already used with different data")
            return {"shipment_id": sid, "event_id": eid, "status": "duplicate_ignored", "action_id": "act-duplicate"}
        latest = s.get("current_position_at")
        if latest and event_time <= _timestamp(latest, "current_position_at"):
            raise ToolError("stale_gps_event", "GPS event is not newer than the current position")
        prev = dict(s)
        event = {"shipment_id": sid, "lat": args["lat"], "lon": args["lon"],
                 "speed_kph": args["speed_kph"], "recorded_at": args["recorded_at"]}
        ctx.store.entity_put(ctx.tenant_id, "gps_event", eid, event)
        s["current_position"] = {"lat": args["lat"], "lon": args["lon"]}
        s["current_position_at"] = _utc_text(event_time)
        s["speed_kph"] = args["speed_kph"]
        ctx.store.entity_put(ctx.tenant_id, "shipment", sid, s)
        aid = _action(ctx, "record_gps_event", args,
                      {"shipment": prev, "_entity_ids": {"shipment": sid, "gps_event": eid}},
                      {"shipment": s, "gps_event": event})
    return {"shipment_id": sid, "event_id": eid, "status": "recorded", "action_id": aid}


def warehouse_scan(ctx, args: dict) -> dict:
    sid = args["shipment_id"]
    with ctx.store.tx():
        s = _entity(ctx, "shipment", sid)
        transitions = {"awaiting_pickup": {"received"}, "ready": {"received"},
                       "received": {"staged"}, "staged": {"loaded"}, "loaded": {"released"},
                       "released": set()}
        scan_type = args["scan_type"]
        if scan_type not in transitions.get(s.get("warehouse_status"), set()):
            raise ToolError("invalid_warehouse_transition", "warehouse scan is not valid for the current checkpoint")
        prev = dict(s)
        s["warehouse_status"] = scan_type
        ctx.store.entity_put(ctx.tenant_id, "shipment", sid, s)
        aid = _action(ctx, "warehouse_scan", args, {"shipment": prev}, {"shipment": s})
    return {"shipment_id": sid, "warehouse_status": s["warehouse_status"], "action_id": aid}


def record_delivery(ctx, args: dict) -> dict:
    sid = args["shipment_id"]
    _timestamp(args["delivered_at"], "delivered_at")
    with ctx.store.tx():
        s = _entity(ctx, "shipment", sid)
        if ctx.user_id.startswith("DRV-") and s.get("driver_id") != ctx.user_id:
            raise ToolError("forbidden", "driver may only complete assigned shipments")
        if s["status"] != "in_transit":
            raise ToolError("not_deliverable", "only in-transit shipments can be completed")
        proof = _entity(ctx, "delivery_proof", args["proof_ref"])
        if proof.get("shipment_id") != sid:
            raise ToolError("proof_shipment_mismatch", "delivery proof reference belongs to another shipment")
        prev = dict(s)
        s.update({"status": "delivered", "proof_ref": args["proof_ref"], "delivered_at": args["delivered_at"], "speed_kph": 0})
        ctx.store.entity_put(ctx.tenant_id, "shipment", sid, s)
        aid = _action(ctx, "record_delivery", args, {"shipment": prev}, {"shipment": s})
    return {"shipment_id": sid, "status": "delivered", "proof_ref": args["proof_ref"], "action_id": aid}


def report_vehicle_issue(ctx, args: dict) -> dict:
    vid = args["vehicle_id"]
    with ctx.store.tx():
        v = _entity(ctx, "vehicle", vid)
        if ctx.user_id.startswith("DRV-") and v.get("assigned_driver_id") != ctx.user_id and v.get("id") != ctx.user_id:
            assigned = any(x.get("vehicle_id") == vid and x.get("driver_id") == ctx.user_id for x in _all(ctx, "shipment"))
            if not assigned:
                raise ToolError("forbidden", "driver may only report issues for their assigned vehicle")
        prev = dict(v)
        v.update({"status": "maintenance", "issue_code": args["issue_code"], "severity": args["severity"]})
        ctx.store.entity_put(ctx.tenant_id, "vehicle", vid, v)
        aid = _action(ctx, "report_vehicle_issue", args, {"vehicle": prev}, {"vehicle": v})
    return {"vehicle_id": vid, "status": "maintenance", "issue_code": args["issue_code"], "action_id": aid}


def _restore(ctx, args: dict, result: dict) -> dict:
    action = next((a for a in ctx.store.list_actions(ctx.tenant_id) if a["id"] == result.get("action_id")), None)
    if not action:
        return {"restored": False}
    previous = action["result"].get("previous")
    if not previous:
        return {"restored": False}
    after = previous.get("_after")
    if not after:
        raise ToolError("compensation_conflict", "action has no post-state snapshot; refusing unsafe restoration")
    if "created_entity" in previous:
        with ctx.store.tx():
            kind, eid = previous["created_entity"], previous["created_id"]
            current = ctx.store.entity_get(ctx.tenant_id, kind, eid)
            if current != after.get(kind):
                raise ToolError("compensation_conflict", "entity changed after the action; refusing deletion")
            ctx.store.execute("DELETE FROM domain_entities WHERE tenant_id=? AND etype=? AND id=?",
                              (ctx.tenant_id, kind, eid))
        return {"restored": True}
    with ctx.store.tx():
        ids = previous.get("_entity_ids", {})
        for kind, expected in after.items():
            eid = ids.get(kind) or (args.get("shipment_id") if kind == "shipment" else
                                    args.get("driver_id") if kind == "driver" else
                                    args.get("vehicle_id") if kind == "vehicle" else None)
            current = ctx.store.entity_get(ctx.tenant_id, kind, eid) if eid else None
            if current != expected:
                raise ToolError("compensation_conflict", f"{kind} changed after the action; refusing unsafe restoration")
        for kind, entity in previous.items():
            if kind in {"_entity_ids", "_after"}:
                continue
            if kind == "event_id":
                # Backward compatibility with the original action record format.
                ctx.store.execute("DELETE FROM domain_entities WHERE tenant_id=? AND etype='gps_event' AND id=?",
                                  (ctx.tenant_id, entity))
            elif kind == "gps_event":
                continue
            else:
                eid = ids.get(kind) or (args.get("shipment_id") if kind == "shipment" else args.get("driver_id") if kind == "driver" else args.get("vehicle_id"))
                if eid:
                    ctx.store.entity_put(ctx.tenant_id, kind, eid, entity)
        if "gps_event" in after:
            eid = ids.get("gps_event")
            if eid:
                ctx.store.execute("DELETE FROM domain_entities WHERE tenant_id=? AND etype='gps_event' AND id=?",
                                  (ctx.tenant_id, eid))
        return {"restored": True}


COMPENSATORS = {name: _restore for name in (
    "create_shipment", "assign_driver", "dispatch_shipment", "reroute_shipment", "record_gps_event",
    "warehouse_scan", "record_delivery", "report_vehicle_issue",
)}
TOOLS = {
    "track_shipment": track_shipment, "list_shipments": list_shipments, "fleet_status": fleet_status,
    "get_eta": get_eta, "optimize_route": optimize_route, "create_shipment": create_shipment,
    "assign_driver": assign_driver, "dispatch_shipment": dispatch_shipment,
    "reroute_shipment": reroute_shipment, "record_gps_event": record_gps_event,
    "warehouse_scan": warehouse_scan, "record_delivery": record_delivery,
    "report_vehicle_issue": report_vehicle_issue,
}


def ai_logic(question: str, evidence: list[dict]) -> dict:
    """Provide verifiable logistics facts from approved retrieved records only."""
    attrs = [e.get("attrs", {}) for e in evidence]
    loads = [a for a in attrs if a.get("metric") == "maximum payload"]
    slas = [a for a in attrs if a.get("metric") == "delivery SLA"]
    verified = []
    if loads:
        lo = min(loads, key=lambda a: a["n"])
        verified.append(f"Most restrictive payload limit among matches: lane {lo['subject']} at {lo['n']} kg")
    if slas:
        best = min(slas, key=lambda a: a["n"])
        verified.append(f"Documented delivery SLA: lane {best['subject']} at {best['n']} hours")
    return {"verified": verified}
