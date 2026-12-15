# API reference (v1)

Machine-readable contracts per domain: `docs/contracts/<domain>/openapi.json` and `tools.mcp.json` (regenerate: `make contracts`; CI fails on drift).
Interactive docs: `/docs`. Every response carries `X-Correlation-ID` (send your own, ≤64 alphanumerics/dashes).

**Auth:** `Authorization: Bearer <token>`; tenant/user/role are in the signed token, scopes derive from the role in `domain.yaml`.
`POST /v1/dev/token` and `/v1/dev/roles` exist only when `APP_ENV != prod`.

| Endpoint | Scope | Notes |
|---|---|---|
| `GET /healthz` `/readyz` `/metrics` | – | liveness / readiness (DB) / Prometheus text |
| `GET /v1/domain` | any | roles, your scopes, prompt versions, feature flags |
| `GET /v1/records` | records:read | core non-AI workflow |
| `POST /v1/ask` · `/v1/ask/stream` (SSE: `meta`,`token`*,`done`) | ask | grounded Q&A; cancel via `POST /v1/ask/{cid}/cancel` or client disconnect |
| `POST /v1/feedback` | ask | rating −1/0/1 + optional correction |
| `POST /v1/documents` · `DELETE /v1/documents/{id}` · `POST …/revoke` · `POST /v1/reindex` | docs:write | |
| `GET /v1/tools` | tools:read | MCP-style manifest filtered to your role |
| `POST /v1/agent/runs` (+`Idempotency-Key`) · `GET …/{id}` · `POST …/{id}/resume` | ask | multi-agent (`tasks[]` shows each agent); checkpointed; write tools pause at `awaiting_approval` |
| `GET /v1/approvals` · `POST …/{id}/approve|reject|compensate` | tools:approve | proposer cannot approve own action |
| `GET /v1/audit` · `GET /v1/ops/budget` | audit:read · ops:read | |

## EnterpriseX ERP endpoints

These routes are mounted only for the `enterprisex` domain and remain available when AI and agents are disabled. They implement the authoritative purchase-to-pay flow documented in [p2p-workflow.md](p2p-workflow.md).

The `agentsphere` domain uses the shared `/v1/tools`, `/v1/agent`, `/v1/approvals`, `/v1/documents`, and `/v1/ops/budget` surfaces for tenant-scoped agent governance. Its domain-specific behavior is documented in [agentsphere-workflow.md](agentsphere-workflow.md).

| Endpoint | Scope | Notes |
|---|---|---|
| `GET/POST /v1/erp/vendors` | records:read / tools:write | tenant-scoped vendor master |
| `POST /v1/erp/purchase-orders` (+`Idempotency-Key`) | tools:write | creates a draft PO with integer-cent prices |
| `GET /v1/erp/purchase-orders/{id}` · `POST …/submit` | records:read / tools:write | draft → pending approval |
| `POST /v1/erp/purchase-orders/{id}/approve` | tools:approve | different-user approval required |
| `POST /v1/erp/purchase-orders/{id}/receipts` (+`Idempotency-Key`) | tools:write | rejects over-receipt and wrong warehouse |
| `POST /v1/erp/invoices` (+`Idempotency-Key`) · `GET …/{id}` | tools:write / records:read | unique vendor invoice number |
| `POST /v1/erp/invoices/{id}/match-and-post` (+`Idempotency-Key`) | tools:approve | three-way match, stock movement, balanced journal |
| `GET /v1/erp/purchase-orders/{id}/status` | records:read | consolidated PO, invoice, and stock view |

**Ask response:** `answer` (generated, sanitized) · `citations[]` (`tag`,`source_ref`,`score`,`snippet`) · `verified_facts[]` (computed) ·
`confidence` · `groundedness` · `warnings[]` (e.g. `conflicting_records`, `quarantined_document:…`, `degraded:…`) · `label` · `correlation_id` · `prompt_version`.
Confidence is a heuristic from retrieval score, numeric grounding and conflicts – **not a probability of correctness**.

**Errors:** `{"error": {"code","message","correlation_id"}}` — 401 `missing_token|invalid_token:*`, 403 `forbidden`, 404 `not_found`,
409 `idempotency_key_reused_with_different_body`, 422 `validation_error`, 429 `rate_limited`, 500 `internal_error` (no internals leaked).
Refusals (blocked input, insufficient evidence) are **200** with `refused: true`.

**Rate limits:** `APP_RATE_LIMIT_PER_MIN` per tenant:user (default 60); per-tenant daily token budget `APP_TENANT_DAILY_TOKEN_BUDGET`.
**Idempotency:** `Idempotency-Key` on `POST /v1/agent/runs` replays the same caller's original run; approvals are exactly-once on the approval id.
**Retention:** documents carry `retention_until`; expired content is excluded immediately and hard-deleted by purge. `ai_requests` keeps hashes/tokens only.
**Human approval points:** every `write` tool; compensation also needs `tools:approve`.
**Known limitations:** see README “Honest limitations”.
