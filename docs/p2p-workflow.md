# EnterpriseX purchase-to-pay workflow

EnterpriseX now has an authoritative, AI-independent purchase-to-pay path. The REST endpoints under `/v1/erp` are the normal business workflow; the assistant and agent can remain disabled without blocking procurement, receiving, or finance operations.

## Flow

```text
vendor → draft PO → pending_approval → approved
                                      ↓
                         partially_received / received
                                      ↓
                         supplier invoice registered
                                      ↓
                         three-way match → posted
                                      ↓
                 stock movement + inventory value + journal
```

A purchase order is tenant-scoped and contains immutable SKU, quantity, and integer-cent price lines. Submission moves it to `pending_approval`; approval requires a different user. Goods receipt is allowed only for an approved or partially received PO, is limited to the remaining ordered quantity, and is idempotent by `Idempotency-Key`.

A supplier invoice is unique by `(tenant_id, vendor_id, invoice_number)`. Posting requires every invoice line to match a PO SKU and unit price, and invoice quantity must not exceed the quantity received. The posting transaction atomically creates the stock movement, updates the stock balance, creates a balanced journal entry (`INVENTORY` debit / `ACCOUNTS_PAYABLE` credit), and marks the invoice posted. A failed match commits none of those records.

## API examples

```bash
# Create a vendor
curl -X POST http://localhost:8000/v1/erp/vendors \
  -H 'Authorization: Bearer TOKEN' \
  -H 'Content-Type: application/json' \
  -d '{"vendor_id":"V-001","name":"Acme Industrial","payment_terms_days":30}'

# Create a PO (the idempotency key is required)
curl -X POST http://localhost:8000/v1/erp/purchase-orders \
  -H 'Authorization: Bearer TOKEN' -H 'Idempotency-Key: po-001' \
  -H 'Content-Type: application/json' \
  -d '{"vendor_id":"V-001","department":"operations","warehouse":"WH-1","lines":[{"sku":"SKU-1","description":"Widget","quantity":10,"unit_price_cents":1250}]}'
```

Available endpoints include vendor listing/creation, PO creation/status/submission/approval, goods receipt, invoice registration, invoice match-and-post, and P2P status reporting. Authorization is scope-based: procurement can create and submit, department managers or finance officers can approve, warehouse operators can receive, and finance officers can match/post.

## Consistency and recovery

All writes use the serialized `Store.tx()` transaction. No generic `domain_entities` record is used as a substitute for the relational P2P tables. Every query includes `tenant_id`; a cross-tenant lookup returns not found. Integer cents avoid floating-point posting errors. Stock quantity and value are derived from immutable movements, and journal lines must balance exactly.

The implementation deliberately does not delete or rewrite posted stock or journal history. A future reversal/credit-note operation should append compensating movements and journal entries. The existing shared audit log records PO creation/submission/approval, receipt, invoice registration, and posting events.

Run the focused tests with:

```bash
python -m pytest -q tests/test_enterprisex_p2p.py tests/test_capstone.py
```
