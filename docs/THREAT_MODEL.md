# Threat model (AI features)

| Threat | Control | Test |
|---|---|---|
| Direct prompt injection ("ignore previous instructions", role hijack, bypass permissions) | Regex screen before any model call → refuse + audit | `test_direct_injection_blocked_before_model` |
| **Indirect** injection in retrieved docs | Evidence scanned; offending chunk quarantined (never reaches prompt), audited; prompt also marks evidence untrusted | `test_indirect_injection_quarantined` |
| Data exfiltration via output (links, markdown images) | Output sanitizer strips images/links not on allowlist; HTML escaped | `test_redact_and_sanitize_output` |
| Cross-tenant / cross-role leakage | `tenant_id` and role in SQL WHERE before scoring; tenant-scoped checkpoints and approvals; pgvector RLS | `test_cross_tenant_never_returned`, `test_role_filter_enforced`, `test_cross_tenant_approval_invisible` |
| Deleted / revoked / expired content | Excluded in query; purge job hard-deletes | `test_deleted_and_revoked_*`, `test_retention_*` |
| PII / secrets in prompts, logs, citations | Redaction before prompt and in citation snippets; `ai_requests` stores hashes/tokens only; `Settings.public()` hides secrets | `test_pii_redacted_*`, `test_retry_then_success_and_metadata_only_persistence` |
| Tool abuse (arbitrary URL/SQL/shell, over-privileged tools) | Closed allowlist from the pack; no generic tools; per-role visibility; strict schemas (`additionalProperties:false`) | `test_unlisted_tool_and_scope_denied`, `test_mcp_manifest_least_privilege` |
| Compromised planner proposes forbidden tool | Plan re-validated against caller's allowed tools → escalate | `test_planner_proposing_forbidden_tool_*` |
| Tool output carries instructions | Output schema-validated and injection-scanned | `test_tool_output_with_injection_is_rejected` |
| Unapproved / duplicate consequential action | Write tools only *propose*; different human approves; exactly-once | `test_write_requires_human_approval_*`, `test_concurrent_approvals_execute_once` |
| Supervisor invents, repeats or trims an instruction | sub-tasks must cover the question verbatim | `test_split_spans`, `test_unsafe_supervisor_plan_is_rejected` |
| Planted document reaches a tool via another agent | tool agents never receive evidence | `test_tool_agents_never_see_documents` |
| Generated text posing as a system result | reviewer withholds it | `test_generated_text_cannot_pose_as_a_system_result` |
| Idempotency key reused by another user | key scoped to user and role | `test_idempotency_key_is_private_to_the_caller` |
| Runaway agent / cost | max steps, max tool calls, per-tenant token budget, rate limit, concurrency cap | `test_bounded_steps_and_tool_budget`, `test_budget_exhaustion_degrades`, `test_rate_limit_returns_429` |
| Secret leakage | key server-side only; prod refuses default secret / mock provider; image bakes nothing; CI secret scan | `test_settings_never_expose_secrets_and_prod_guards` |

**Known gaps:** regex injection screening is a heuristic first line (the structural controls above are what actually bound damage);
no semantic/ML classifier; the hash embedder cannot detect paraphrased indirect injections that avoid trigger phrases (they can only
affect text answers, never permissions or tools); dev tokens are not a production identity system.
