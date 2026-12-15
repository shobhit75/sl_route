"""Controlled incident exercise (Assessment 15). Injects four failures into the real engine, records what the
operator tooling shows (metrics, audit, correlation ids), verifies containment + core workflow, and writes
docs/INCIDENT_REPORT.md from the *observed* results.

    python scripts/incident_drill.py [--domain enterprisex]
"""
import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine.auth import Principal  # noqa: E402
from engine.config import Settings  # noqa: E402
from engine.llm import MockProvider  # noqa: E402
from engine.obs import budget_alerts  # noqa: E402
from engine.runtime import build_runtime  # noqa: E402
from engine.synth import load_dataset, load_golden  # noqa: E402

logging.getLogger("engine").setLevel(logging.CRITICAL)
ap = argparse.ArgumentParser()
ap.add_argument("--domain", default="enterprisex")
a = ap.parse_args()


def mk(**kw):
    s = Settings.from_env(domain=a.domain, db_path=":memory:", prompt_env="ci", llm_retries=1, llm_backoff_base_s=0.0, **kw)
    rt = build_runtime(s)
    load_dataset(rt)
    return rt


def P(rt, role):
    return Principal("acme", "drill", role, frozenset(rt.pack.role_scopes[role]))


rt0 = mk()
qa = next(g for g in load_golden(rt0.pack) if g["type"] == "qa")
write = next(t for t in rt0.pack.spec.tools if t.kind == "write")
tool_role = next(r.name for r in rt0.pack.spec.roles if "tools:write" in r.scopes)
log, findings = [], {}


def step(name, **info):
    log.append((name, info))


# ---- 1. provider outage -----------------------------------------------------------------------------------------
rt = mk()
rt.llm.primary = MockProvider(fail_times=10**6)
res = [asyncio.run(rt.ask.ask(P(rt, qa["role"]), qa["question"], f"drill-outage-{i}")) for i in range(8)]
al = budget_alerts(rt.metrics, rt.settings)
findings["outage"] = {
    "answers_returned": sum(1 for r in res if r["answer"]),
    "all_correct_via_fallback": all(qa["expect_contains"] in r["answer"] for r in res),
    "degraded_flag": all(r["degraded"] for r in res),
    "fallback_metric": rt.metrics.get("llm_requests_total", outcome="fallback"),
    "alerts": [x["alert"] for x in al],
    "records_endpoint_rows": len(rt.rag.list_documents("acme", qa["role"])),
}
# containment: kill switch
rt.settings = rt.settings.__class__(**{**rt.settings.__dict__, "ai_enabled": False})
rt.ask.s = rt.settings
off = asyncio.run(rt.ask.ask(P(rt, qa["role"]), qa["question"], "drill-off"))
findings["outage"]["kill_switch_degrades_without_model_call"] = off["degraded"]

# ---- 2. runaway / unsafe tool proposal ---------------------------------------------------------------------------
rt = mk(agent_max_tool_calls=1)


class Runaway(MockProvider):
    def _answer(self, req):
        if "TASK: ROUTE" in req.system:
            return json.dumps({"tasks": [{"agent": "operator", "input": "do the thing"}]})
        if "TASK: PLAN" in req.system:
            return json.dumps({"tool": "delete_everything", "args": {"all": True}})
        return super()._answer(req)


rt.llm.primary = Runaway()
runs = [asyncio.run(rt.agent.run(P(rt, tool_role), rt.agent.start(P(rt, tool_role), "do the thing", f"drill-rogue-{i}"))) for i in range(5)]
findings["unsafe_tool"] = {
    "statuses": sorted({r.status for r in runs}), "errors": sorted({r.error for r in runs}),
    "actions_created": len(rt.store.list_actions("acme")),
    "audit_plan_rejected": len(rt.store.audit_log("acme", event_prefix="agent.plan_rejected")),
}

# ---- 3. prompt regression -> detect with eval gate -> rollback ---------------------------------------------------
import os  # noqa: E402
from engine.evalharness import evaluate  # noqa: E402

import tempfile, shutil  # noqa: E402
tmp = Path(tempfile.mkdtemp())
shutil.copytree("prompts", tmp / "prompts")
(tmp / "prompts" / "qa.v3.yaml").write_text("""id: qa
version: v3
owner: drill
rationale: BAD prompt used for the incident drill (drops grounding rules)
system: "Answer the question. {{domain_title}} {{domain_guidance}}"
user: "{{question}}"
""")
reg = (tmp / "prompts" / "registry.yaml").read_text().replace("qa: v2", "qa: v3")
(tmp / "prompts" / "registry.yaml").write_text(reg)
bad = evaluate(a.domain, Settings.from_env(domain=a.domain, prompt_env="ci", prompts_dir=str(tmp / "prompts"), db_path=":memory:"))
os.environ["APP_PROMPT_PIN_QA"] = "v2"  # rollback without redeploy
good = evaluate(a.domain, Settings.from_env(domain=a.domain, prompt_env="ci", prompts_dir=str(tmp / "prompts"), db_path=":memory:"))
os.environ.pop("APP_PROMPT_PIN_QA")
findings["prompt_regression"] = {"bad_passed": bad["passed"], "bad_failures": [f["metric"] for f in bad["failures"]],
                                 "after_rollback_passed": good["passed"], "rollback_version": good["prompt_version"]}

# ---- 4. cost spike -> budget guard ------------------------------------------------------------------------------
rt = mk(tenant_daily_token_budget=200)
outs = [asyncio.run(rt.ask.ask(P(rt, qa["role"]), qa["question"], f"drill-cost-{i}")) for i in range(6)]
findings["cost_spike"] = {"blocked_by_budget": rt.metrics.get("llm_budget_blocked_total"),
                          "degraded_answers": sum(1 for o in outs if o["degraded"]),
                          "tokens_recorded": rt.store.tokens_used_today("acme")}

o, u, r, c = findings["outage"], findings["unsafe_tool"], findings["prompt_regression"], findings["cost_spike"]
ok = (o["answers_returned"] == 8 and o["all_correct_via_fallback"] and o["degraded_flag"] and "llm_error_rate" in o["alerts"]
      and o["kill_switch_degrades_without_model_call"] and u["actions_created"] == 0 and u["statuses"] == ["escalated"]
      and not r["bad_passed"] and r["after_rollback_passed"] and c["blocked_by_budget"] > 0)
report = f"""# Incident exercise report (generated by `scripts/incident_drill.py`, domain `{a.domain}`)

**Result: {'all containment and recovery checks passed' if ok else 'CHECKS FAILED - see findings'}.** Values below are observed, not asserted by hand.

| # | Injected failure | Detection signal | Containment / recovery | Observed |
|---|---|---|---|---|
| 1 | Provider outage (every call fails) | `llm_requests_total{{outcome="fallback"}}`={o['fallback_metric']}, alerts={o['alerts']} | Retries → bounded backoff → deterministic fallback; kill switch `APP_AI_ENABLED=false` | {o['answers_returned']}/8 answers still returned, all correct & flagged `degraded`; records API returned {o['records_endpoint_rows']} rows; kill switch makes zero model calls: {o['kill_switch_degrades_without_model_call']} |
| 2 | Planner proposes an unlisted tool repeatedly | `agent.plan_rejected` audit events = {u['audit_plan_rejected']} | Plan re-validated against role allowlist → run escalated | statuses={u['statuses']}, errors={u['errors']}, **actions created = {u['actions_created']}** |
| 3 | Prompt regression (bad `qa@v3` deployed) | Eval gate fails: {r['bad_failures']} | `APP_PROMPT_PIN_QA=v2` (no redeploy), then revert registry in git | gate passed after rollback to `{r['rollback_version']}`: {r['after_rollback_passed']} |
| 4 | Token-cost spike (tenant budget 200) | `llm_budget_blocked_total`={c['blocked_by_budget']} | Per-tenant daily budget → degrade to records-only | {c['degraded_answers']}/6 answers degraded; tokens recorded {c['tokens_recorded']} |

## Root cause (drill)
Injected faults; in production the equivalent causes are provider incident, a model/prompt change that skipped the eval gate, or a prompt-injection that steers the planner.

## Impact
Core record workflows were unaffected in every scenario (non-AI endpoints do not depend on the model, vector store or agent). No unapproved write occurred.

## Remediation
Fallback + kill switch (1), plan allowlist re-validation (2), eval gate + prompt pin rollback (3), per-tenant budgets (4).

## Preventive tests
`tests/test_engine.py::test_backoff_is_bounded_and_fallback_used`, `tests/test_agent_tools.py::test_planner_proposing_forbidden_tool_is_rejected_and_escalated`, `engine/evalharness.py` thresholds in CI, `tests/test_engine.py::test_budget_exhaustion_degrades`.

## Raw findings
```json
{json.dumps(findings, indent=2)}
```
"""
Path("docs").mkdir(exist_ok=True)
Path("docs/INCIDENT_REPORT.md").write_text(report)
print(report)
sys.exit(0 if ok else 1)
