"""EnterpriseX purchase-to-pay vertical slice tests."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from conftest import make_rt
from domains.enterprisex import p2p
from engine.api import create_app


def seed(rt):
    p2p.seed_vendor(rt.store, "acme", "V-001", "Acme Industrial", 30)
    return p2p.create_purchase_order(
        rt.store, "acme", "V-001", "operations", "WH-1",
        [{"sku": "SKU-1", "description": "Widget", "quantity": 10, "unit_price_cents": 1250}],
        "alice", "po-1",
    )


def approved_po(rt):
    po = seed(rt)
    p2p.submit_purchase_order(rt.store, "acme", po["id"], "alice")
    return p2p.approve_purchase_order(rt.store, "acme", po["id"], "bob", "within limit")


def test_purchase_to_pay_posts_stock_and_balanced_journal():
    rt = make_rt("enterprisex")
    po = approved_po(rt)
    receipt = p2p.receive_goods(rt.store, "acme", po["id"], "WH-1", [{"line_no": 1, "sku": "SKU-1", "quantity": 10}], "warehouse", "gr-1")
    assert receipt["status"] == "posted"
    invoice = p2p.register_supplier_invoice(
        rt.store, "acme", "V-001", po["id"], "INV-001",
        [{"sku": "SKU-1", "quantity": 10, "unit_price_cents": 1250}], "finance", "inv-1",
    )
    posted = p2p.match_and_post_invoice(rt.store, "acme", invoice["id"], "finance", "post-1")
    assert posted["status"] == "posted"
    stock = rt.store.one("SELECT quantity, value_cents FROM erp_stock_balances WHERE tenant_id='acme' AND warehouse='WH-1' AND sku='SKU-1'")
    assert stock == {"quantity": 10, "value_cents": 12_500}
    journal = rt.store.query("SELECT SUM(debit_cents) AS debit, SUM(credit_cents) AS credit FROM erp_journal_lines WHERE tenant_id='acme'")[0]
    assert journal == {"debit": 12_500, "credit": 12_500}
    assert rt.store.one("SELECT status FROM erp_purchase_orders WHERE tenant_id='acme' AND id=?", (po["id"],))["status"] == "received"


def test_receipt_cannot_exceed_order_and_retry_is_idempotent():
    rt = make_rt("enterprisex")
    po = approved_po(rt)
    with pytest.raises(p2p.P2PError, match="receipt exceeds order"):
        p2p.receive_goods(rt.store, "acme", po["id"], "WH-1", [{"line_no": 1, "sku": "SKU-1", "quantity": 11}], "warehouse", "gr-over")
    first = p2p.receive_goods(rt.store, "acme", po["id"], "WH-1", [{"line_no": 1, "sku": "SKU-1", "quantity": 5}], "warehouse", "gr-retry")
    replay = p2p.receive_goods(rt.store, "acme", po["id"], "WH-1", [{"line_no": 1, "sku": "SKU-1", "quantity": 5}], "warehouse", "gr-retry")
    assert first["id"] == replay["id"]
    assert rt.store.one("SELECT quantity_received FROM erp_purchase_order_lines WHERE tenant_id='acme' AND po_id=?", (po["id"],))["quantity_received"] == 5


def test_three_way_match_rejects_price_or_quantity_mismatch_without_posting():
    rt = make_rt("enterprisex")
    po = approved_po(rt)
    p2p.receive_goods(rt.store, "acme", po["id"], "WH-1", [{"line_no": 1, "sku": "SKU-1", "quantity": 10}], "warehouse", "gr-2")
    invoice = p2p.register_supplier_invoice(rt.store, "acme", "V-001", po["id"], "INV-002",
                                            [{"sku": "SKU-1", "quantity": 10, "unit_price_cents": 1300}], "finance", "inv-2")
    with pytest.raises(p2p.P2PError, match="three way match failed"):
        p2p.match_and_post_invoice(rt.store, "acme", invoice["id"], "finance", "post-2")
    assert rt.store.one("SELECT COUNT(*) AS n FROM erp_journal_entries WHERE tenant_id='acme'")["n"] == 0
    assert rt.store.one("SELECT COUNT(*) AS n FROM erp_stock_movements WHERE tenant_id='acme'")["n"] == 0


def test_approval_rejects_self_approval_and_cross_tenant_access():
    rt = make_rt("enterprisex")
    po = seed(rt)
    p2p.submit_purchase_order(rt.store, "acme", po["id"], "alice")
    with pytest.raises(p2p.P2PError, match="self approval forbidden"):
        p2p.approve_purchase_order(rt.store, "acme", po["id"], "alice")
    with pytest.raises(p2p.P2PError, match="purchase order not found"):
        p2p.get_purchase_order(rt.store, "globex", po["id"])


def token(client, tenant, user, role):
    response = client.post("/v1/dev/token", json={"tenant_id": tenant, "user_id": user, "role": role})
    return {"Authorization": "Bearer " + response.json()["token"]}


def test_p2p_api_works_without_ai_and_enforces_authentication():
    rt = make_rt("enterprisex", ai_enabled=False, agent_enabled=False)
    p2p.seed_vendor(rt.store, "acme", "V-API", "API Vendor")
    client = TestClient(create_app(runtime=rt))
    procurement = token(client, "acme", "alice", "procurement_officer")
    manager = token(client, "acme", "bob", "department_manager")
    body = {"vendor_id": "V-API", "department": "operations", "warehouse": "WH-1",
            "lines": [{"sku": "SKU-API", "description": "API item", "quantity": 2, "unit_price_cents": 500}]}
    assert client.post("/v1/erp/purchase-orders", json=body, headers=procurement).status_code == 400
    headers = {**procurement, "Idempotency-Key": "api-po-1"}
    created = client.post("/v1/erp/purchase-orders", json=body, headers=headers)
    assert created.status_code == 201 and created.json()["status"] == "draft"
    po_id = created.json()["id"]
    assert client.post(f"/v1/erp/purchase-orders/{po_id}/submit", headers=procurement).json()["status"] == "pending_approval"
    assert client.post(f"/v1/erp/purchase-orders/{po_id}/approve", json={}, headers=manager).json()["status"] == "approved"
    assert client.get(f"/v1/erp/purchase-orders/{po_id}", headers=token(client, "globex", "other", "procurement_officer")).status_code == 404
