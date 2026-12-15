# Operations runbook

## Feature flags / kill switches (env, no redeploy of code)
`APP_AI_ENABLED=false` → records-only answers, zero model calls · `APP_AGENT_ENABLED=false` → agent runs refuse · `APP_AGENT_MODE=single` → roll back from the multi-agent team to the single agent · `APP_LLM_PROVIDER` / `APP_FALLBACK_PROVIDER` · `APP_RATE_LIMIT_PER_MIN`.

## Prompt / model change process
1. New file `prompts/<id>.vN.yaml` with `owner`, `version`, `rationale`. 2. Point an environment at it in `prompts/registry.yaml` (dev → ci → prod, separate PRs).
3. `make eval-compare` → paste `docs/PROMPT_CHANGES.md` into the PR (template has the checklist: behaviour, security, cost, regression). CODEOWNERS enforces review.
4. CI eval gate must pass; any `critical` metric failure blocks release.

## Rollback
- Fast: `APP_PROMPT_PIN_QA=<previous>` (see `rollback:` in the registry) and restart — no code deploy.
- Permanent: revert the registry PR. Model/provider: change `APP_LLM_MODEL` / `APP_LLM_PROVIDER` or rely on the automatic fallback.

## Alerts (GET `/v1/ops/budget`, `/metrics`)
`llm_error_rate` > `APP_ERROR_RATE_BUDGET` · `llm_p95_latency_ms` > `APP_LATENCY_BUDGET_MS` · `llm_cost_usd` > `APP_DAILY_COST_BUDGET_USD`.
Also watch `injection_blocked_total`, `ask_refusals_total`, `rate_limited_total`, `llm_budget_blocked_total`.

## Triage with a correlation id
`SELECT * FROM ai_requests WHERE correlation_id=?` (provider, attempts, latency, tokens, error code) and `GET /v1/audit` filtered by prefix (`tool.`, `approval.`, `retrieval.`, `ask.`).

## Drill
`python scripts/incident_drill.py` reproduces outage / rogue planner / prompt regression / cost spike and rewrites `docs/INCIDENT_REPORT.md`.

## Production checklist
`APP_ENV=prod` (refuses default secret and mock provider) · TLS at the ingress · secrets via secret manager, not images · run the pgvector migration · put your IdP in front of the `Principal` boundary · ship `/metrics` to your monitoring.
