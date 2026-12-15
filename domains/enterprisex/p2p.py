"""Authoritative EnterpriseX purchase-to-pay workflow.

All monetary values are integer cents and all quantities are integer units. Every
operation is tenant-scoped and uses the Store transaction boundary. Posted stock
and journal history is append-only; corrections use compensation/reversal.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from engine.store import Store, new_id, utcnow


class P2PError(Exception):
    def __init__(self, code: str, message: str | None = None):
        super().__init__(message or code.replace("_", " "))
        self.code = code
        self.message = message or code.replace("_", " ")


@dataclass(frozen=True)
class PurchaseLine:
    sku: str
    description: str
    quantity: int
    unit_price_cents: int


def setup(store: Store) -> None:
    store.execute("""CREATE TABLE IF NOT EXISTS erp_vendors (
        tenant_id TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active', payment_terms_days INTEGER NOT NULL DEFAULT 30,
        created_at TEXT NOT NULL, PRIMARY KEY (tenant_id, id))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_purchase_orders (
        tenant_id TEXT NOT NULL, id TEXT NOT NULL, vendor_id TEXT NOT NULL,
        status TEXT NOT NULL, department TEXT NOT NULL, warehouse TEXT NOT NULL,
        total_cents INTEGER NOT NULL, created_by TEXT NOT NULL, approved_by TEXT,
        approval_rationale TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, id), FOREIGN KEY (tenant_id, vendor_id) REFERENCES erp_vendors(tenant_id, id))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_purchase_order_lines (
        tenant_id TEXT NOT NULL, po_id TEXT NOT NULL, line_no INTEGER NOT NULL,
        sku TEXT NOT NULL, description TEXT NOT NULL, quantity_ordered INTEGER NOT NULL,
        unit_price_cents INTEGER NOT NULL, quantity_received INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (tenant_id, po_id, line_no), FOREIGN KEY (tenant_id, po_id) REFERENCES erp_purchase_orders(tenant_id, id))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_goods_receipts (
        tenant_id TEXT NOT NULL, id TEXT NOT NULL, po_id TEXT NOT NULL, warehouse TEXT NOT NULL,
        status TEXT NOT NULL, received_by TEXT NOT NULL, idempotency_key TEXT NOT NULL,
        created_at TEXT NOT NULL, PRIMARY KEY (tenant_id, id), UNIQUE (tenant_id, idempotency_key))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_goods_receipt_lines (
        tenant_id TEXT NOT NULL, receipt_id TEXT NOT NULL, po_id TEXT NOT NULL, line_no INTEGER NOT NULL,
        sku TEXT NOT NULL, quantity INTEGER NOT NULL,
        PRIMARY KEY (tenant_id, receipt_id, line_no))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_supplier_invoices (
        tenant_id TEXT NOT NULL, id TEXT NOT NULL, vendor_id TEXT NOT NULL, po_id TEXT NOT NULL,
        invoice_number TEXT NOT NULL, status TEXT NOT NULL, total_cents INTEGER NOT NULL,
        created_by TEXT NOT NULL, created_at TEXT NOT NULL, matched_at TEXT,
        PRIMARY KEY (tenant_id, id), UNIQUE (tenant_id, vendor_id, invoice_number))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_supplier_invoice_lines (
        tenant_id TEXT NOT NULL, invoice_id TEXT NOT NULL, line_no INTEGER NOT NULL,
        sku TEXT NOT NULL, quantity INTEGER NOT NULL, unit_price_cents INTEGER NOT NULL,
        PRIMARY KEY (tenant_id, invoice_id, line_no))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_stock_balances (
        tenant_id TEXT NOT NULL, warehouse TEXT NOT NULL, sku TEXT NOT NULL,
        quantity INTEGER NOT NULL DEFAULT 0, value_cents INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (tenant_id, warehouse, sku), CHECK (quantity >= 0))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_stock_movements (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, warehouse TEXT NOT NULL, sku TEXT NOT NULL,
        quantity INTEGER NOT NULL, value_cents INTEGER NOT NULL, ref_type TEXT NOT NULL,
        ref_id TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE (tenant_id, ref_type, ref_id, sku))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_journal_entries (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, ref_type TEXT NOT NULL, ref_id TEXT NOT NULL,
        status TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE (tenant_id, ref_type, ref_id))""")
    store.execute("""CREATE TABLE IF NOT EXISTS erp_journal_lines (
        entry_id TEXT NOT NULL, tenant_id TEXT NOT NULL, account TEXT NOT NULL,
        debit_cents INTEGER NOT NULL DEFAULT 0, credit_cents INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (entry_id, account), CHECK (debit_cents >= 0 AND credit_cents >= 0),
        CHECK (NOT (debit_cents > 0 AND credit_cents > 0)))""")
    store.execute("CREATE INDEX IF NOT EXISTS idx_erp_po_tenant_status ON erp_purchase_orders(tenant_id, status)")
    store.execute("CREATE INDEX IF NOT EXISTS idx_erp_invoice_tenant_status ON erp_supplier_invoices(tenant_id, status)")


def _require_positive(value: int, name: str) -> None:
    if not isinstance(value, int) or value <= 0:
        raise P2PError("invalid_" + name)


def _line_total(line: dict) -> int:
    _require_positive(line.get("quantity"), "quantity")
    _require_positive(line.get("unit_price_cents"), "unit_price")
    return line["quantity"] * line["unit_price_cents"]


def seed_vendor(store: Store, tenant_id: str, vendor_id: str, name: str, payment_terms_days: int = 30) -> dict:
    _require_positive(payment_terms_days, "payment_terms")
    with store.tx():
        store.execute("INSERT OR IGNORE INTO erp_vendors VALUES (?,?,?,?,?,?)",
                      (tenant_id, vendor_id, name.strip(), "active", payment_terms_days, utcnow()))
    return get_vendor(store, tenant_id, vendor_id)


def get_vendor(store: Store, tenant_id: str, vendor_id: str) -> dict:
    row = store.one("SELECT * FROM erp_vendors WHERE tenant_id=? AND id=? AND status='active'", (tenant_id, vendor_id))
    if not row:
        raise P2PError("vendor_not_found")
    return row


def create_purchase_order(store: Store, tenant_id: str, vendor_id: str, department: str,
                          warehouse: str, lines: list[dict], created_by: str, idem_key: str) -> dict:
    if not lines or len(lines) > 100 or not idem_key:
        raise P2PError("invalid_purchase_order")
    get_vendor(store, tenant_id, vendor_id)
    normalized = []
    total = 0
    for i, line in enumerate(lines, 1):
        if not line.get("sku") or not line.get("description"):
            raise P2PError("invalid_line")
        amount = _line_total(line)
        total += amount
        normalized.append((i, line["sku"], line["description"], line["quantity"], line["unit_price_cents"]))
    po_id = "PO-" + idem_key
    with store.tx():
        prior = store.one("SELECT * FROM erp_purchase_orders WHERE tenant_id=? AND id=?", (tenant_id, po_id))
        if prior:
            return get_purchase_order(store, tenant_id, po_id)
        now = utcnow()
        store.execute("INSERT INTO erp_purchase_orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (tenant_id, po_id, vendor_id, "draft", department, warehouse, total, created_by, None, None, now, now))
        for line in normalized:
            store.execute("INSERT INTO erp_purchase_order_lines VALUES (?,?,?,?,?,?,?,0)",
                          (tenant_id, po_id, *line))
        store.audit("erp.purchase_order.created", tenant_id=tenant_id, actor=created_by, po_id=po_id, total_cents=total)
    return get_purchase_order(store, tenant_id, po_id)


def get_purchase_order(store: Store, tenant_id: str, po_id: str) -> dict:
    po = store.one("SELECT * FROM erp_purchase_orders WHERE tenant_id=? AND id=?", (tenant_id, po_id))
    if not po:
        raise P2PError("purchase_order_not_found")
    po["lines"] = store.query("SELECT * FROM erp_purchase_order_lines WHERE tenant_id=? AND po_id=? ORDER BY line_no", (tenant_id, po_id))
    return po


def submit_purchase_order(store: Store, tenant_id: str, po_id: str, actor: str) -> dict:
    with store.tx():
        po = get_purchase_order(store, tenant_id, po_id)
        if po["created_by"] != actor and po["status"] != "draft":
            raise P2PError("invalid_purchase_order_state")
        if po["status"] != "draft":
            raise P2PError("invalid_purchase_order_state")
        store.execute("UPDATE erp_purchase_orders SET status='pending_approval', updated_at=? WHERE tenant_id=? AND id=?", (utcnow(), tenant_id, po_id))
        store.audit("erp.purchase_order.submitted", tenant_id=tenant_id, actor=actor, po_id=po_id)
    return get_purchase_order(store, tenant_id, po_id)


def approve_purchase_order(store: Store, tenant_id: str, po_id: str, approver: str, rationale: str = "") -> dict:
    with store.tx():
        po = get_purchase_order(store, tenant_id, po_id)
        if po["status"] != "pending_approval":
            raise P2PError("invalid_purchase_order_state")
        if po["created_by"] == approver:
            raise P2PError("self_approval_forbidden")
        store.execute("UPDATE erp_purchase_orders SET status='approved', approved_by=?, approval_rationale=?, updated_at=? WHERE tenant_id=? AND id=?",
                      (approver, rationale, utcnow(), tenant_id, po_id))
        store.audit("erp.purchase_order.approved", tenant_id=tenant_id, actor=approver, po_id=po_id)
    return get_purchase_order(store, tenant_id, po_id)


def receive_goods(store: Store, tenant_id: str, po_id: str, warehouse: str, lines: list[dict], received_by: str, idem_key: str) -> dict:
    if not lines or not idem_key:
        raise P2PError("invalid_receipt")
    with store.tx():
        po = get_purchase_order(store, tenant_id, po_id)
        if po["status"] not in {"approved", "partially_received"} or po["warehouse"] != warehouse:
            raise P2PError("purchase_order_not_receivable")
        receipt_id = "GR-" + idem_key
        prior = store.one("SELECT * FROM erp_goods_receipts WHERE tenant_id=? AND idempotency_key=?", (tenant_id, idem_key))
        if prior:
            return get_receipt(store, tenant_id, prior["id"])
        checked = []
        for item in lines:
            _require_positive(item.get("quantity"), "quantity")
            line = next((x for x in po["lines"] if x["line_no"] == item.get("line_no")), None)
            if not line or line["sku"] != item.get("sku") or line["quantity_received"] + item["quantity"] > line["quantity_ordered"]:
                raise P2PError("receipt_exceeds_order")
            checked.append((line, item["quantity"]))
        now = utcnow()
        store.execute("INSERT INTO erp_goods_receipts VALUES (?,?,?,?,?,?,?,?)",
                      (tenant_id, receipt_id, po_id, warehouse, "posted", received_by, idem_key, now))
        for line, qty in checked:
            store.execute("INSERT INTO erp_goods_receipt_lines VALUES (?,?,?,?,?,?)",
                          (tenant_id, receipt_id, po_id, line["line_no"], line["sku"], qty))
            store.execute("UPDATE erp_purchase_order_lines SET quantity_received=quantity_received+? WHERE tenant_id=? AND po_id=? AND line_no=?",
                          (qty, tenant_id, po_id, line["line_no"]))
        updated = get_purchase_order(store, tenant_id, po_id)
        status = "received" if all(x["quantity_received"] == x["quantity_ordered"] for x in updated["lines"]) else "partially_received"
        store.execute("UPDATE erp_purchase_orders SET status=?, updated_at=? WHERE tenant_id=? AND id=?", (status, now, tenant_id, po_id))
        store.audit("erp.goods_receipt.posted", tenant_id=tenant_id, actor=received_by, po_id=po_id, receipt_id=receipt_id)
    return get_receipt(store, tenant_id, receipt_id)


def get_receipt(store: Store, tenant_id: str, receipt_id: str) -> dict:
    row = store.one("SELECT * FROM erp_goods_receipts WHERE tenant_id=? AND id=?", (tenant_id, receipt_id))
    if not row:
        raise P2PError("receipt_not_found")
    row["lines"] = store.query("SELECT * FROM erp_goods_receipt_lines WHERE tenant_id=? AND receipt_id=? ORDER BY line_no", (tenant_id, receipt_id))
    return row


def register_supplier_invoice(store: Store, tenant_id: str, vendor_id: str, po_id: str, invoice_number: str,
                              lines: list[dict], created_by: str, idem_key: str) -> dict:
    if not lines or not invoice_number.strip() or not idem_key:
        raise P2PError("invalid_invoice")
    po = get_purchase_order(store, tenant_id, po_id)
    if po["vendor_id"] != vendor_id or po["status"] not in {"received", "partially_received"}:
        raise P2PError("invoice_not_receivable")
    total = sum(_line_total(x) for x in lines)
    invoice_id = "INV-" + idem_key
    with store.tx():
        prior = store.one("SELECT * FROM erp_supplier_invoices WHERE tenant_id=? AND id=?", (tenant_id, invoice_id))
        if prior:
            return get_invoice(store, tenant_id, invoice_id)
        if store.one("SELECT 1 FROM erp_supplier_invoices WHERE tenant_id=? AND vendor_id=? AND invoice_number=?", (tenant_id, vendor_id, invoice_number)):
            raise P2PError("duplicate_invoice_number")
        now = utcnow()
        store.execute("INSERT INTO erp_supplier_invoices VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (tenant_id, invoice_id, vendor_id, po_id, invoice_number, "registered", total, created_by, now, None))
        for i, line in enumerate(lines, 1):
            store.execute("INSERT INTO erp_supplier_invoice_lines VALUES (?,?,?,?,?,?)",
                          (tenant_id, invoice_id, i, line["sku"], line["quantity"], line["unit_price_cents"]))
        store.audit("erp.supplier_invoice.registered", tenant_id=tenant_id, actor=created_by, invoice_id=invoice_id, po_id=po_id)
    return get_invoice(store, tenant_id, invoice_id)


def get_invoice(store: Store, tenant_id: str, invoice_id: str) -> dict:
    row = store.one("SELECT * FROM erp_supplier_invoices WHERE tenant_id=? AND id=?", (tenant_id, invoice_id))
    if not row:
        raise P2PError("invoice_not_found")
    row["lines"] = store.query("SELECT * FROM erp_supplier_invoice_lines WHERE tenant_id=? AND invoice_id=? ORDER BY line_no", (tenant_id, invoice_id))
    return row


def match_and_post_invoice(store: Store, tenant_id: str, invoice_id: str, actor: str, idem_key: str) -> dict:
    with store.tx():
        inv = get_invoice(store, tenant_id, invoice_id)
        if inv["status"] == "posted":
            return get_invoice(store, tenant_id, invoice_id)
        if inv["status"] not in {"registered", "matched"}:
            raise P2PError("invalid_invoice_state")
        po = get_purchase_order(store, tenant_id, inv["po_id"])
        receipts = store.query("SELECT sku, SUM(quantity) AS quantity FROM erp_goods_receipt_lines WHERE tenant_id=? AND po_id=? GROUP BY sku", (tenant_id, po["id"]))
        received = {r["sku"]: r["quantity"] for r in receipts}
        ordered = {r["sku"]: r for r in po["lines"]}
        for line in inv["lines"]:
            p = ordered.get(line["sku"])
            if not p or line["unit_price_cents"] != p["unit_price_cents"] or line["quantity"] > received.get(line["sku"], 0):
                raise P2PError("three_way_match_failed")
        if inv["status"] == "matched" and store.one("SELECT 1 FROM erp_journal_entries WHERE tenant_id=? AND ref_type='supplier_invoice' AND ref_id=?", (tenant_id, invoice_id)):
            return get_invoice(store, tenant_id, invoice_id)
        entry_id = "JE-" + invoice_id
        stock_account, ap_account = "INVENTORY", "ACCOUNTS_PAYABLE"
        debit = inv["total_cents"]
        existing = store.one("SELECT * FROM erp_journal_entries WHERE tenant_id=? AND id=?", (tenant_id, entry_id))
        if not existing:
            store.execute("INSERT INTO erp_journal_entries VALUES (?,?,?,?,?,?)", (entry_id, tenant_id, "supplier_invoice", invoice_id, "posted", utcnow()))
            store.execute("INSERT INTO erp_journal_lines VALUES (?,?,?,?,?)", (entry_id, tenant_id, stock_account, debit, 0))
            store.execute("INSERT INTO erp_journal_lines VALUES (?,?,?,?,?)", (entry_id, tenant_id, ap_account, 0, debit))
            for line in inv["lines"]:
                po_line = ordered[line["sku"]]
                value = line["quantity"] * line["unit_price_cents"]
                movement_id = f"SM-{invoice_id}-{line['line_no']}"
                store.execute("INSERT INTO erp_stock_movements VALUES (?,?,?,?,?,?,?,?,?)",
                              (movement_id, tenant_id, po["warehouse"], line["sku"], line["quantity"], value, "supplier_invoice", invoice_id, utcnow()))
                store.execute("INSERT INTO erp_stock_balances VALUES (?,?,?,?,?) ON CONFLICT(tenant_id,warehouse,sku) DO UPDATE SET quantity=quantity+excluded.quantity, value_cents=value_cents+excluded.value_cents",
                              (tenant_id, po["warehouse"], line["sku"], line["quantity"], value))
        store.execute("UPDATE erp_supplier_invoices SET status='posted', matched_at=? WHERE tenant_id=? AND id=?", (utcnow(), tenant_id, invoice_id))
        store.audit("erp.supplier_invoice.posted", tenant_id=tenant_id, actor=actor, invoice_id=invoice_id, journal_entry_id=entry_id, idempotency_key=idem_key)
    return get_invoice(store, tenant_id, invoice_id)


def p2p_status(store: Store, tenant_id: str, po_id: str) -> dict:
    po = get_purchase_order(store, tenant_id, po_id)
    invoices = store.query("SELECT * FROM erp_supplier_invoices WHERE tenant_id=? AND po_id=? ORDER BY created_at", (tenant_id, po_id))
    stock = store.query("SELECT * FROM erp_stock_balances WHERE tenant_id=? AND warehouse=? AND sku IN (SELECT sku FROM erp_purchase_order_lines WHERE tenant_id=? AND po_id=?)",
                       (tenant_id, po["warehouse"], tenant_id, po_id))
    return {"purchase_order": po, "invoices": invoices, "stock": stock}
