"""REST registration for the EnterpriseX purchase-to-pay vertical slice."""
from __future__ import annotations

from typing import Callable

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from domains.enterprisex import p2p


class POLineIn(BaseModel):
    sku: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=200)
    quantity: int = Field(gt=0, le=1_000_000)
    unit_price_cents: int = Field(gt=0, le=100_000_000)


class PurchaseOrderIn(BaseModel):
    vendor_id: str = Field(min_length=1, max_length=80)
    department: str = Field(min_length=1, max_length=80)
    warehouse: str = Field(min_length=1, max_length=80)
    lines: list[POLineIn] = Field(min_length=1, max_length=100)


class VendorIn(BaseModel):
    vendor_id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=200)
    payment_terms_days: int = Field(gt=0, le=3650)


class ApprovalIn(BaseModel):
    rationale: str = Field(default="", max_length=500)


class ReceiptLineIn(BaseModel):
    line_no: int = Field(gt=0)
    sku: str = Field(min_length=1, max_length=80)
    quantity: int = Field(gt=0, le=1_000_000)


class ReceiptIn(BaseModel):
    warehouse: str = Field(min_length=1, max_length=80)
    lines: list[ReceiptLineIn] = Field(min_length=1, max_length=100)


class InvoiceLineIn(BaseModel):
    sku: str = Field(min_length=1, max_length=80)
    quantity: int = Field(gt=0, le=1_000_000)
    unit_price_cents: int = Field(gt=0, le=100_000_000)


class InvoiceIn(BaseModel):
    vendor_id: str = Field(min_length=1, max_length=80)
    po_id: str = Field(min_length=1, max_length=100)
    invoice_number: str = Field(min_length=1, max_length=100)
    lines: list[InvoiceLineIn] = Field(min_length=1, max_length=100)


_NOT_FOUND = {"vendor_not_found", "purchase_order_not_found", "receipt_not_found", "invoice_not_found"}
_FORBIDDEN = {"self_approval_forbidden"}
_CONFLICT = {
    "invalid_purchase_order_state", "purchase_order_not_receivable", "receipt_exceeds_order",
    "invoice_not_receivable", "duplicate_invoice_number", "invalid_invoice_state", "three_way_match_failed",
}


def _raise(exc: p2p.P2PError) -> None:
    if exc.code in _NOT_FOUND:
        status = 404
    elif exc.code in _FORBIDDEN:
        status = 403
    elif exc.code in _CONFLICT:
        status = 409
    else:
        status = 422
    raise HTTPException(status, exc.code) from None


def register_enterprisex_routes(app: FastAPI, rt, principal: Callable, need: Callable) -> None:
    """Mount ordinary ERP routes without making the AI/agent a required dependency."""

    @app.get("/v1/erp/vendors", tags=["erp procurement"])
    def list_vendors(p=Depends(need("records:read"))):
        return {"vendors": rt.store.query("SELECT * FROM erp_vendors WHERE tenant_id=? AND status='active' ORDER BY name", (p.tenant_id,))}

    @app.post("/v1/erp/vendors", tags=["erp procurement"])
    def create_vendor(body: VendorIn, p=Depends(need("tools:write"))):
        try:
            out = p2p.seed_vendor(rt.store, p.tenant_id, body.vendor_id, body.name, body.payment_terms_days)
            rt.store.audit("erp.vendor.created", tenant_id=p.tenant_id, actor=p.user_id, vendor_id=body.vendor_id)
            return out
        except p2p.P2PError as exc:
            _raise(exc)

    @app.post("/v1/erp/purchase-orders", tags=["erp procurement"], status_code=201)
    def create_po(body: PurchaseOrderIn, idempotency_key: str | None = Header(default=None), p=Depends(need("tools:write"))):
        if not idempotency_key:
            raise HTTPException(400, "missing_idempotency_key")
        try:
            return p2p.create_purchase_order(rt.store, p.tenant_id, body.vendor_id, body.department, body.warehouse,
                                             [x.model_dump() for x in body.lines], p.user_id, idempotency_key)
        except p2p.P2PError as exc:
            _raise(exc)

    @app.get("/v1/erp/purchase-orders/{po_id}", tags=["erp procurement"])
    def get_po(po_id: str, p=Depends(need("records:read"))):
        try:
            return p2p.get_purchase_order(rt.store, p.tenant_id, po_id)
        except p2p.P2PError as exc:
            _raise(exc)

    @app.post("/v1/erp/purchase-orders/{po_id}/submit", tags=["erp procurement"])
    def submit_po(po_id: str, p=Depends(need("tools:write"))):
        try:
            return p2p.submit_purchase_order(rt.store, p.tenant_id, po_id, p.user_id)
        except p2p.P2PError as exc:
            _raise(exc)

    @app.post("/v1/erp/purchase-orders/{po_id}/approve", tags=["erp procurement"])
    def approve_po(po_id: str, body: ApprovalIn, p=Depends(need("tools:approve"))):
        try:
            return p2p.approve_purchase_order(rt.store, p.tenant_id, po_id, p.user_id, body.rationale)
        except p2p.P2PError as exc:
            _raise(exc)

    @app.post("/v1/erp/purchase-orders/{po_id}/receipts", tags=["erp inventory"], status_code=201)
    def receive_po(po_id: str, body: ReceiptIn, idempotency_key: str | None = Header(default=None), p=Depends(need("tools:write"))):
        if not idempotency_key:
            raise HTTPException(400, "missing_idempotency_key")
        try:
            return p2p.receive_goods(rt.store, p.tenant_id, po_id, body.warehouse,
                                     [x.model_dump() for x in body.lines], p.user_id, idempotency_key)
        except p2p.P2PError as exc:
            _raise(exc)

    @app.post("/v1/erp/invoices", tags=["erp finance"], status_code=201)
    def register_invoice(body: InvoiceIn, idempotency_key: str | None = Header(default=None), p=Depends(need("tools:write"))):
        if not idempotency_key:
            raise HTTPException(400, "missing_idempotency_key")
        try:
            return p2p.register_supplier_invoice(rt.store, p.tenant_id, body.vendor_id, body.po_id, body.invoice_number,
                                                  [x.model_dump() for x in body.lines], p.user_id, idempotency_key)
        except p2p.P2PError as exc:
            _raise(exc)

    @app.get("/v1/erp/invoices/{invoice_id}", tags=["erp finance"])
    def get_invoice(invoice_id: str, p=Depends(need("records:read"))):
        try:
            return p2p.get_invoice(rt.store, p.tenant_id, invoice_id)
        except p2p.P2PError as exc:
            _raise(exc)

    @app.post("/v1/erp/invoices/{invoice_id}/match-and-post", tags=["erp finance"])
    def match_invoice(invoice_id: str, idempotency_key: str | None = Header(default=None), p=Depends(need("tools:approve"))):
        if not idempotency_key:
            raise HTTPException(400, "missing_idempotency_key")
        try:
            return p2p.match_and_post_invoice(rt.store, p.tenant_id, invoice_id, p.user_id, idempotency_key)
        except p2p.P2PError as exc:
            _raise(exc)

    @app.get("/v1/erp/purchase-orders/{po_id}/status", tags=["erp reporting"])
    def p2p_status(po_id: str, p=Depends(need("records:read"))):
        try:
            return p2p.p2p_status(rt.store, p.tenant_id, po_id)
        except p2p.P2PError as exc:
            _raise(exc)
