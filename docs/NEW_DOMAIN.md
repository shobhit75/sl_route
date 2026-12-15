# Add a domain in ~1 hour

```bash
cp -r domains/hr domains/mydomain          # start from the closest pack
$EDITOR domains/mydomain/domain.yaml       # name, title, ≥5 roles, 1 read + 1 write tool, synth spec
$EDITOR domains/mydomain/logic.py          # setup(), TOOLS, COMPENSATORS, ai_logic()
rm -rf domains/mydomain/data && make data  # deterministic synthetic data + golden set + MANIFEST
make test-domain DOMAIN=mydomain && make eval DOMAIN=mydomain
```
Add the name to the CI matrix in `.github/workflows/ci.yml`. Nothing in `engine/`, `ui/`, `tests/` or `scripts/` changes.

**Pack contract (enforced at load time by `DomainSpec`):** ≥5 roles; known scopes only; some role holds `audit:read`, `tools:approve`, `ops:read`;
every write tool has `requires_approval: true`; tools have strict input/output JSON Schemas, an `example` question, `triggers`, and `arg_patterns`
(used by the deterministic mock planner); every declared tool has an implementation in `logic.py`.

**Write-tool rules:** run inside `ctx.store.tx()`; guard by state (so retries fail safely); use `ctx.idempotency_key` (= approval id) in ids; call
`ctx.store.record_action(...)`; provide a compensator that restores state exactly once.
