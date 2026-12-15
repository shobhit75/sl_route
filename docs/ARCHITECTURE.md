# Architecture

```
            ┌────────────── Streamlit shell (ui/app.py) ──────────────┐
            │  tabs: Assistant · Agent · Records · Approvals · Audit   │
            └───────────────────────────┬─────────────────────────────┘
                                        │ HTTPS + Bearer token (tenant, user, role → scopes server-side)
┌───────────────────────────────────────▼───────────────────────────────────────┐
│ FastAPI /v1  (engine/api.py)  correlation-id · rate limit · safe errors        │
│  ask / ask-stream / feedback │ agent runs │ approvals │ documents │ audit/ops  │
├──────────────┬──────────────┬───────────┬──────────────┬───────────────────────┤
│ AskService   │ AgentRunner  │ ToolGate- │ RagIndex     │ LLMService            │
│ guard→retrieve│ guard→retrieve│ way       │ ingest/chunk │ provider boundary,    │
│ →quarantine  │ →plan→act→   │ allowlist,│ embed/filter │ retries, timeout,     │
│ →redact→LLM  │ validate→    │ schemas,  │ reindex/     │ fallback, budgets,    │
│ →sanitize    │ approval→    │ approvals,│ purge        │ metadata-only logging │
│ →cite        │ respond      │ compensate│              │                       │
├──────────────┴──────────────┴───────────┴──────────────┴───────────────────────┤
│ Store (SQLite runtime / pgvector schema in migrations/pg)                       │
└──────────────────────────────────────────────────────────────────────────────────┘
        domain pack plugs in here:  domain.yaml (roles, tools, schemas) + logic.py (ai_logic, tool impls)
```

## Request flow: user → retrieval/planning → tool → validation/approval → response
```mermaid
sequenceDiagram
  participant U as User
  participant API as FastAPI
  participant G as Guard
  participant R as RAG (tenant+role filter)
  participant L as LLM (planner / answerer)
  participant T as Tool gateway
  participant H as Human approver
  U->>API: POST /v1/agent/runs (token, Idempotency-Key)
  API->>G: injection scan, length limits
  G-->>API: blocked → escalate + audit (model never called)
  API->>R: retrieve(tenant, role) excluding deleted/revoked/expired
  R-->>API: evidence (injected evidence quarantined, PII redacted)
  API->>L: plan(tools visible to this role only)
  L-->>API: {tool, args}
  API->>T: re-validate name, scope, JSON schema
  alt read tool
    T-->>API: validated output (also injection-scanned)
  else write tool
    T-->>API: approval created (pending) – nothing changed
    H->>T: approve (different person, tools:approve)
    T->>T: execute once (idempotent on approval id) + audit who/what
  end
  API->>L: answer from evidence (versioned prompt)
  API-->>U: sanitized answer + citations + confidence + "AI-generated" label + verified facts
```

## Multi-agent orchestration
`/v1/agent/runs` runs a team by default (`engine/multiagent.py`, shared by every domain):

```mermaid
flowchart LR
  Q[question] --> G[guard] --> S[supervisor]
  S --> R[researcher: documents, no tools]
  S --> O[operator: read tools]
  S --> A[action: proposes writes]
  R --> V[reviewer] 
  O --> V
  A --> V
  V --> C[composer] --> OUT[succeeded / awaiting_approval / escalated / failed]
```

| Control | Behaviour |
|---|---|
| Supervisor can only split | Sub-tasks must be spans of the question that cover it apart from connectors; otherwise the run escalates |
| Separation of context | Supervisor and tool agents never see retrieved documents |
| Least privilege | An agent is offered only if the caller's role holds tools for it |
| Shared limits | `APP_AGENT_MAX_TASKS` (4), `APP_AGENT_MAX_TOOL_CALLS` (2) across the whole run, tenant token budget |
| Reviewer (rule-based, no model) | Withholds generated answers with no citations, unsupported numbers, instruction-like or fake "verified" text |
| Order | Lookups and research run concurrently; proposed writes run afterwards, each with its own approval |

Limits: each sub-task is read on its own, so "look up X and transfer it" has no way to pass a value between agents,
and pronouns are not resolved. The mock supervisor splits only on `;`, `and then`, `then`, `and also`, question marks
and `and` before a command word. `/v1/ask` (the Assistant tab) stays a single grounded Q&A call.

`APP_AGENT_MODE=single` restores the one-planner graph below; paused runs can be resumed in either mode.

## Key design decisions
- **Authorization happens in code, not in the prompt.** Tenant, role and scope filters are SQL `WHERE` clauses and gateway checks;
  the model never sees data the caller cannot, and never chooses its own permissions.
- **Generated vs verified is explicit.** `answer` is labelled model output; `verified_facts` come from deterministic
  `ai_logic()` over authorized records.
- **Graceful degradation.** Model outage → fallback provider → records-only answer. `ai_enabled=false` / `agent_enabled=false` are kill switches; `/v1/records` never depends on AI.
- **Exactly-once writes.** The approval id is the idempotency key; decisions run inside one transaction; domain tools are written to be state-machine guarded.
