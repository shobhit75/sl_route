# AgentSphere workflow

AgentSphere is implemented as a domain pack on top of the shared tenant-safe AI engine. The shared FastAPI surface provides knowledge ingestion and retrieval, agent runs, checkpoints, streaming, approvals, audit events, budgets, and the MCP-style tool manifest. The domain pack adds the AgentSphere-specific agent configuration and governance operations.

## Governance operations

`get_agent_config` is a read-only tool. It returns only the agent record in the caller's tenant and exposes the active prompt version, tool allowlist, and configured daily token boundary.

`publish_prompt` and `set_usage_limit` are write tools. They never change state when proposed. The tool gateway creates a pending approval, enforces a different approver by default, validates the complete request again at execution time, and records an auditable action. A repeated approval decision is replay-safe.

Prompt publication updates the agent's active prompt version and stores the prompt under the tenant-scoped entity namespace. Usage-limit changes are rejected when either new limit is below already-consumed usage. Both operations have compensation handlers that restore the prior snapshot exactly once.

## Security boundaries

All domain entities are keyed by `(tenant_id, entity_type, id)` through the runtime store. The tool gateway filters tools by role scope before a planner sees them, validates JSON schemas before execution, and scans tool output for instruction-like content. Knowledge retrieval remains tenant- and role-filtered through the shared RAG layer. Model output is treated as untrusted and cannot bypass tool approval or usage controls.

## Demonstration

```bash
make run-api DOMAIN=agentsphere
# obtain a development token for an organization_owner role
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/v1/tools
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{"question":"Show the configuration for agent AG-001"}'
```

For a write request, inspect the returned `approval_id`, approve it with a separate `platform_administrator` or `organization_owner`, and use `/v1/approvals/{approval_id}/compensate` if a controlled rollback is required.

## Tests and limitations

Focused coverage is in `tests/test_agentsphere.py`. The pack uses synthetic records and the repository's deterministic mock model in CI. It does not claim production billing, external provider settlement, encryption-at-rest, or a real Postgres runtime store; those remain deployment integrations described in the platform documentation.
