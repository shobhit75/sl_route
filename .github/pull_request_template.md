## What changed
<!-- prompt / agent graph / tool schema / model config / threshold / code -->

## Why (rationale)

## Before / after examples
<!-- Paste output of `make eval-compare` or representative Q&A before and after -->

## Review checklist
- [ ] **Behaviour**: golden set passes (`make eval-all`)
- [ ] **Security**: injection / tenant / role cases still pass; new tools are least-privilege + approval-gated if they write
- [ ] **Cost**: token delta noted (`docs/PROMPT_CHANGES.md`)
- [ ] **Regression risk** and **rollback** version identified (`prompts/registry.yaml: rollback`)
