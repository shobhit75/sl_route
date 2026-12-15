-- EnterpriseX purchase-to-pay schema. Monetary values are integer cents; quantities are integer units.
-- The application sets app.tenant_id on each connection before accessing tenant-scoped tables.

CREATE TABLE erp_vendors (
  tenant_id text NOT NULL, id text NOT NULL, name text NOT NULL,
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','inactive')),
  payment_terms_days integer NOT NULL CHECK (payment_terms_days > 0),
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (tenant_id, id)
);
CREATE TABLE erp_purchase_orders (
  tenant_id text NOT NULL, id text NOT NULL, vendor_id text NOT NULL,
  status text NOT NULL CHECK (status IN ('draft','pending_approval','approved','partially_received','received','cancelled')),
  department text NOT NULL, warehouse text NOT NULL, total_cents bigint NOT NULL CHECK (total_cents > 0),
  created_by text NOT NULL, approved_by text, approval_rationale text,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id), FOREIGN KEY (tenant_id, vendor_id) REFERENCES erp_vendors(tenant_id, id)
);
CREATE TABLE erp_purchase_order_lines (
  tenant_id text NOT NULL, po_id text NOT NULL, line_no integer NOT NULL CHECK (line_no > 0),
  sku text NOT NULL, description text NOT NULL, quantity_ordered bigint NOT NULL CHECK (quantity_ordered > 0),
  unit_price_cents bigint NOT NULL CHECK (unit_price_cents > 0), quantity_received bigint NOT NULL DEFAULT 0 CHECK (quantity_received >= 0),
  PRIMARY KEY (tenant_id, po_id, line_no), FOREIGN KEY (tenant_id, po_id) REFERENCES erp_purchase_orders(tenant_id, id)
);
CREATE TABLE erp_goods_receipts (
  tenant_id text NOT NULL, id text NOT NULL, po_id text NOT NULL, warehouse text NOT NULL,
  status text NOT NULL CHECK (status IN ('posted','reversed')), received_by text NOT NULL,
  idempotency_key text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id), UNIQUE (tenant_id, idempotency_key)
);
CREATE TABLE erp_goods_receipt_lines (
  tenant_id text NOT NULL, receipt_id text NOT NULL, po_id text NOT NULL, line_no integer NOT NULL,
  sku text NOT NULL, quantity bigint NOT NULL CHECK (quantity > 0), PRIMARY KEY (tenant_id, receipt_id, line_no)
);
CREATE TABLE erp_supplier_invoices (
  tenant_id text NOT NULL, id text NOT NULL, vendor_id text NOT NULL, po_id text NOT NULL,
  invoice_number text NOT NULL, status text NOT NULL CHECK (status IN ('registered','matched','posted','reversed')),
  total_cents bigint NOT NULL CHECK (total_cents > 0), created_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), matched_at timestamptz,
  PRIMARY KEY (tenant_id, id), UNIQUE (tenant_id, vendor_id, invoice_number)
);
CREATE TABLE erp_supplier_invoice_lines (
  tenant_id text NOT NULL, invoice_id text NOT NULL, line_no integer NOT NULL,
  sku text NOT NULL, quantity bigint NOT NULL CHECK (quantity > 0), unit_price_cents bigint NOT NULL CHECK (unit_price_cents > 0),
  PRIMARY KEY (tenant_id, invoice_id, line_no)
);
CREATE TABLE erp_stock_balances (
  tenant_id text NOT NULL, warehouse text NOT NULL, sku text NOT NULL,
  quantity bigint NOT NULL DEFAULT 0 CHECK (quantity >= 0), value_cents bigint NOT NULL DEFAULT 0 CHECK (value_cents >= 0),
  PRIMARY KEY (tenant_id, warehouse, sku)
);
CREATE TABLE erp_stock_movements (
  id text PRIMARY KEY, tenant_id text NOT NULL, warehouse text NOT NULL, sku text NOT NULL,
  quantity bigint NOT NULL, value_cents bigint NOT NULL, ref_type text NOT NULL, ref_id text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), UNIQUE (tenant_id, ref_type, ref_id, sku)
);
CREATE TABLE erp_journal_entries (
  id text PRIMARY KEY, tenant_id text NOT NULL, ref_type text NOT NULL, ref_id text NOT NULL,
  status text NOT NULL CHECK (status IN ('posted','reversed')), created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, ref_type, ref_id)
);
CREATE TABLE erp_journal_lines (
  entry_id text NOT NULL REFERENCES erp_journal_entries(id), tenant_id text NOT NULL, account text NOT NULL,
  debit_cents bigint NOT NULL DEFAULT 0 CHECK (debit_cents >= 0), credit_cents bigint NOT NULL DEFAULT 0 CHECK (credit_cents >= 0),
  CHECK (NOT (debit_cents > 0 AND credit_cents > 0)), PRIMARY KEY (entry_id, account)
);

CREATE INDEX erp_po_tenant_status ON erp_purchase_orders (tenant_id, status);
CREATE INDEX erp_invoice_tenant_status ON erp_supplier_invoices (tenant_id, status);
CREATE INDEX erp_stock_tenant_sku ON erp_stock_balances (tenant_id, sku);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['erp_vendors','erp_purchase_orders','erp_purchase_order_lines','erp_goods_receipts','erp_goods_receipt_lines','erp_supplier_invoices','erp_supplier_invoice_lines','erp_stock_balances','erp_stock_movements','erp_journal_entries','erp_journal_lines'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY %I_tenant_isolation ON %I USING (tenant_id = current_setting(''app.tenant_id'', true))', t, t);
  END LOOP;
END $$;
