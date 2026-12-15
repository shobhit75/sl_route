"""RouteSphere domain-pack tests; state-changing workflows use the shared approval gateway."""
from __future__ import annotations

import pytest

from conftest import make_rt
from engine.auth import Principal
from engine.tools import ToolError


def principal(rt, role, user, tenant="acme"):
    return Principal(tenant, user, role, frozenset(rt.pack.role_scopes[role]))


def approve(rt, proposed, user="planner-1"):
    return rt.tools.decide(principal(rt, "fleet_planner", user), proposed["approval_id"], True, "reviewed demo action")


def test_route_sphere_roles_tools_and_tenant_scoped_seed_data():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    assert rt.pack.spec.title == "RouteSphere"
    assert {"dispatcher", "driver", "warehouse_operator", "customer", "fleet_administrator"} <= set(rt.pack.role_scopes)
    assert {"track_shipment", "assign_driver", "record_gps_event", "record_delivery"} <= set(rt.tools.decls)

    acme = rt.tools.propose(principal(rt, "customer_service", "support-1"), "track_shipment", {"shipment_id": "SHP-5001"})
    assert acme["result"]["destination"] == "Bhopal"
    with pytest.raises(ToolError, match="not found"):
        rt.tools.propose(principal(rt, "customer_service", "support-1", "globex"), "track_shipment", {"shipment_id": "SHP-9999"})


def test_driver_and_customer_records_are_scoped_to_their_own_assignments():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    driver = principal(rt, "driver", "DRV-101")
    assert rt.tools.propose(driver, "track_shipment", {"shipment_id": "SHP-5001"})["status"] == "executed"
    with pytest.raises(ToolError, match="assigned shipments"):
        rt.tools.propose(driver, "track_shipment", {"shipment_id": "SHP-5002"})
    customer = principal(rt, "customer", "CUST-301")
    assert [x["shipment_id"] for x in rt.tools.propose(customer, "list_shipments", {})["result"]["shipments"]] == ["SHP-5001", "SHP-5003"]
    with pytest.raises(ToolError, match="own shipments"):
        rt.tools.propose(customer, "get_eta", {"shipment_id": "SHP-5002"})


def test_assignment_enforces_available_driver_and_vehicle_capacity_and_is_compensable():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    dispatcher = principal(rt, "dispatcher", "dispatcher-1")
    proposal = rt.tools.propose(dispatcher, "assign_driver", {
        "shipment_id": "SHP-5003", "driver_id": "DRV-103", "vehicle_id": "VEH-1003",
    })
    assert proposal["status"] == "pending_approval"
    approved = approve(rt, proposal)
    assert approved["status"] == "executed"
    assert rt.store.entity_get("acme", "shipment", "SHP-5003")["status"] == "assigned"
    assert rt.store.entity_get("acme", "vehicle", "VEH-1003")["status"] == "assigned"
    undone = rt.tools.compensate(principal(rt, "fleet_planner", "planner-1"), proposal["approval_id"])
    assert undone["status"] == "compensated"
    assert rt.store.entity_get("acme", "shipment", "SHP-5003")["status"] == "ready"
    assert rt.store.entity_get("acme", "vehicle", "VEH-1003")["status"] == "available"


def test_compensation_refuses_to_undo_assignment_after_dispatch():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    dispatcher = principal(rt, "dispatcher", "dispatcher-1")
    assignment = rt.tools.propose(dispatcher, "assign_driver", {
        "shipment_id": "SHP-5003", "driver_id": "DRV-103", "vehicle_id": "VEH-1003",
    })
    assert approve(rt, assignment)["status"] == "executed"
    dispatch = rt.tools.propose(dispatcher, "dispatch_shipment", {"shipment_id": "SHP-5003"})
    assert approve(rt, dispatch)["status"] == "executed"

    with pytest.raises(ToolError) as err:
        rt.tools.compensate(principal(rt, "fleet_planner", "planner-2"), assignment["approval_id"])
    assert err.value.code == "compensation_conflict"
    assert rt.store.entity_get("acme", "shipment", "SHP-5003")["status"] == "in_transit"
    assert rt.tools.get_approval(principal(rt, "fleet_planner", "planner-2"), assignment["approval_id"])["compensated"] == 0


def test_dispatch_requires_assignment_and_write_approval():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    proposal = rt.tools.propose(principal(rt, "dispatcher", "dispatcher-1"), "dispatch_shipment", {"shipment_id": "SHP-5003"})
    assert proposal["status"] == "pending_approval"
    result = approve(rt, proposal)
    assert result["status"] == "failed"
    assert result["error"] == "shipment_not_dispatchable"
    assert rt.store.entity_get("acme", "shipment", "SHP-5003")["status"] == "ready"


def test_driver_cannot_propose_write_tools_and_proposer_cannot_self_approve():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    driver = principal(rt, "driver", "DRV-101")
    visible = {t.name for t in rt.tools.allowed_for(driver)}
    assert "track_shipment" in visible and "record_gps_event" not in visible
    assert "reroute_shipment" not in visible and "create_shipment" not in visible
    with pytest.raises(ToolError, match="lacks the scope"):
        rt.tools.propose(driver, "reroute_shipment", {"shipment_id": "SHP-5001", "new_hub": "Bhopal"})
    warehouse = principal(rt, "warehouse_operator", "warehouse-1")
    assert "warehouse_scan" in {t.name for t in rt.tools.allowed_for(warehouse)}
    assert "reroute_shipment" not in {t.name for t in rt.tools.allowed_for(warehouse)}
    dispatcher = principal(rt, "dispatcher", "same-user")
    proposal = rt.tools.propose(dispatcher, "reroute_shipment", {"shipment_id": "SHP-5001", "new_hub": "Dewas"})
    with pytest.raises(ToolError, match="proposer cannot approve"):
        rt.tools.decide(principal(rt, "fleet_planner", "same-user"), proposal["approval_id"], True)


def test_duplicate_gps_event_is_idempotent_but_reused_id_with_new_payload_fails():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    args = {"shipment_id": "SHP-5001", "event_id": "GPS-DEMO-501", "lat": 22.9, "lon": 76.0,
            "speed_kph": 42, "recorded_at": "2026-12-15T08:30:00Z"}
    dispatcher = principal(rt, "dispatcher", "dispatcher-1")
    first = rt.tools.propose(dispatcher, "record_gps_event", args)
    assert approve(rt, first)["status"] == "executed"
    assert rt.store.entity_get("acme", "shipment", "SHP-5001")["current_position"] == {"lat": 22.9, "lon": 76.0}

    duplicate = rt.tools.propose(dispatcher, "record_gps_event", args)
    result = approve(rt, duplicate)
    assert result["status"] == "executed"
    assert result["result"]["status"] == "duplicate_ignored"
    changed = dict(args, lat=23.0)
    conflict = rt.tools.propose(dispatcher, "record_gps_event", changed)
    failed = approve(rt, conflict)
    assert failed["status"] == "failed"
    assert failed["error"] == "event_id_conflict"


def test_gps_rejects_impossible_timestamps_and_stale_positions():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    dispatcher = principal(rt, "dispatcher", "dispatcher-1")
    impossible = rt.tools.propose(dispatcher, "record_gps_event", {
        "shipment_id": "SHP-5001", "event_id": "GPS-BAD-DATE", "lat": 22.9, "lon": 76.0,
        "speed_kph": 42, "recorded_at": "2026-13-45T08:30:00Z",
    })
    assert approve(rt, impossible)["error"] == "invalid_timestamp"

    valid = rt.tools.propose(dispatcher, "record_gps_event", {
        "shipment_id": "SHP-5001", "event_id": "GPS-NEWER-501", "lat": 22.9, "lon": 76.0,
        "speed_kph": 42, "recorded_at": "2026-12-15T08:30:00Z",
    })
    assert approve(rt, valid)["status"] == "executed"
    stale = rt.tools.propose(dispatcher, "record_gps_event", {
        "shipment_id": "SHP-5001", "event_id": "GPS-OLDER-501", "lat": 22.8, "lon": 75.9,
        "speed_kph": 30, "recorded_at": "2026-12-15T08:20:00Z",
    })
    assert approve(rt, stale)["error"] == "stale_gps_event"
    assert rt.store.entity_get("acme", "shipment", "SHP-5001")["current_position"] == {"lat": 22.9, "lon": 76.0}


def test_warehouse_scans_must_follow_checkpoint_order():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    operator = principal(rt, "warehouse_operator", "warehouse-1")
    jump = rt.tools.propose(operator, "warehouse_scan", {"shipment_id": "SHP-5003", "scan_type": "released"})
    assert approve(rt, jump)["error"] == "invalid_warehouse_transition"
    assert rt.store.entity_get("acme", "shipment", "SHP-5003")["warehouse_status"] == "ready"

    for scan_type in ("received", "staged", "loaded", "released"):
        proposal = rt.tools.propose(operator, "warehouse_scan", {"shipment_id": "SHP-5003", "scan_type": scan_type})
        assert approve(rt, proposal)["status"] == "executed"
    assert rt.store.entity_get("acme", "shipment", "SHP-5003")["warehouse_status"] == "released"


def test_delivery_requires_stored_proof_for_the_same_shipment():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    dispatcher = principal(rt, "dispatcher", "dispatcher-1")
    missing = rt.tools.propose(dispatcher, "record_delivery", {
        "shipment_id": "SHP-5001", "proof_ref": "POD-NOT-STORED", "delivered_at": "2026-12-15T10:30:00Z",
    })
    assert approve(rt, missing)["error"] == "not_found"
    mismatched = rt.tools.propose(dispatcher, "record_delivery", {
        "shipment_id": "SHP-5001", "proof_ref": "POD-DEMO-5002", "delivered_at": "2026-12-15T10:30:00Z",
    })
    assert approve(rt, mismatched)["error"] == "proof_shipment_mismatch"
    assert rt.store.entity_get("acme", "shipment", "SHP-5001")["status"] == "in_transit"


def test_route_optimization_and_eta_are_explicitly_synthetic():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    user = principal(rt, "dispatcher", "dispatcher-1")
    route = rt.tools.propose(user, "optimize_route", {"shipment_id": "SHP-5001"})["result"]
    eta = rt.tools.propose(user, "get_eta", {"shipment_id": "SHP-5001"})["result"]
    assert route["distance_km"] > 0
    assert "synthetic coordinates" in route["method"]
    assert "not a live traffic feed" in eta["basis"]


def test_create_and_delivery_writes_support_compensation():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    dispatcher = principal(rt, "dispatcher", "dispatcher-1")
    proposal = rt.tools.propose(dispatcher, "create_shipment", {
        "shipment_id": "SHP-5100", "origin": "Delhi", "destination": "Jaipur", "weight_kg": 800,
    })
    assert approve(rt, proposal)["status"] == "executed"
    assert rt.store.entity_get("acme", "shipment", "SHP-5100")["status"] == "ready"
    rt.tools.compensate(principal(rt, "fleet_planner", "planner-1"), proposal["approval_id"])
    assert rt.store.entity_get("acme", "shipment", "SHP-5100") is None

    pod = rt.tools.propose(dispatcher, "record_delivery", {
        "shipment_id": "SHP-5001", "proof_ref": "POD-DEMO-5001", "delivered_at": "2026-12-15T10:30:00Z",
    })
    assert approve(rt, pod)["status"] == "executed"
    assert rt.store.entity_get("acme", "shipment", "SHP-5001")["status"] == "delivered"
    rt.tools.compensate(principal(rt, "fleet_planner", "planner-1"), pod["approval_id"])
    restored = rt.store.entity_get("acme", "shipment", "SHP-5001")
    assert restored["status"] == "in_transit"
    assert restored["proof_ref"] is None


def test_invalid_location_and_non_positive_shipment_weight_are_rejected_by_contracts():
    rt = make_rt("logistics", ai_enabled=False, agent_enabled=False)
    dispatcher = principal(rt, "dispatcher", "dispatcher-1")
    with pytest.raises(ToolError, match="above maximum"):
        rt.tools.propose(dispatcher, "record_gps_event", {
            "shipment_id": "SHP-5001", "event_id": "GPS-BAD-01", "lat": 91, "lon": 0,
            "speed_kph": 10, "recorded_at": "2026-12-15T08:30:00Z",
        })
    with pytest.raises(ToolError, match="below minimum"):
        rt.tools.propose(dispatcher, "create_shipment", {
            "shipment_id": "SHP-5101", "origin": "Delhi", "destination": "Jaipur", "weight_kg": 0,
        })
