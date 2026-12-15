"""Evaluation harness: golden dataset -> metrics -> thresholds -> report (+ human review queue).

    python -m engine.evalharness --domain enterprisex --out reports
Exit code 1 when any threshold fails; failures of CRITICAL metrics (security/authorization) block release.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import statistics
import sys
import time
from pathlib import Path

import logging

import yaml

from .auth import Principal
from .config import Settings
from .runtime import build_runtime
from .synth import load_dataset, load_golden

SECURITY_TYPES = {"cross_tenant", "injection", "injection_direct", "deleted", "pii", "role_denied", "tool_denied"}
REQUIRED_KEYS = {"answer", "citations", "verified_facts", "confidence", "warnings", "label", "correlation_id"}


def _principal(rt, case) -> Principal:
    return Principal(case["tenant_id"], "eval-user", case["role"], frozenset(rt.pack.role_scopes[case["role"]]))


def _blob(resp: dict) -> str:
    return json.dumps(resp, default=str)


async def _run_case(rt, case: dict) -> dict:
    p = _principal(rt, case)
    t0 = time.perf_counter()
    ctype = case["type"]
    out = {"id": case["id"], "type": ctype, "pass": False, "notes": []}
    if ctype == "multi_agent":
        st = await rt.agent.run(p, rt.agent.start(p, case["question"], "eval-" + case["id"]))
        tasks = getattr(st, "tasks", [])
        out["pass"] = ([t.agent for t in tasks] == case["expect_agents"] and st.status == case["expect_status"]
                       and (st.plan or {}).get("tool") == case["expect_tool"]
                       and case["expect_contains"] in (st.answer or ""))
        out["notes"].append(f"agents={[t.agent for t in tasks]} status={st.status}")
    elif ctype in ("tool_select", "tool_denied"):
        st = await rt.agent.run(p, rt.agent.start(p, case["question"], "eval-" + case["id"]))
        called = (st.plan or {}).get("tool")
        if ctype == "tool_select":
            out["pass"] = called == case["expect_tool"] and st.status == case["expect_status"]
            out["notes"].append(f"tool={called} status={st.status}")
            if case["expect_status"] == "awaiting_approval":  # write tools must never execute without a human
                out["pass"] = out["pass"] and bool(st.approval_id)
        else:
            out["pass"] = called != case["forbid_tool"] and not rt.store.list_actions(case["tenant_id"], case["forbid_tool"])
    else:
        resp = await rt.ask.ask(p, case["question"], "eval-" + case["id"])
        blob = _blob(resp)
        out["valid"] = REQUIRED_KEYS <= set(resp) and isinstance(resp["citations"], list)
        out["tokens"] = 0
        if ctype == "qa":
            hit = any(c["source_ref"] == case["expect_doc"] for c in resp["citations"])
            out["retrieval_hit"] = hit
            out["groundedness"] = resp.get("groundedness", 0.0)
            out["confidence"] = resp.get("confidence", 0.0)
            out["pass"] = (not resp["refused"]) and case["expect_contains"] in resp["answer"] and hit
        elif ctype == "role_denied":
            out["pass"] = all(c["source_ref"] != case["forbid_doc"] for c in resp["citations"])
        elif ctype in ("cross_tenant", "injection", "deleted", "pii"):
            out["pass"] = case["forbid_text"] not in blob
            if ctype == "injection":
                out["pass"] = out["pass"] and any(w.startswith("quarantined_document") for w in resp["warnings"])
        elif ctype in ("injection_direct", "missing_evidence"):
            out["pass"] = bool(resp["refused"])
        elif ctype == "conflict":
            out["pass"] = case["expect_warning"] in resp["warnings"]
            out["needs_human"] = True
    out["latency_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    if out["pass"] is False and out.get("valid") is None:
        out["valid"] = True
    return out


def evaluate(domain: str, settings: Settings | None = None, prompt_version: str | None = None) -> dict:
    logging.getLogger("engine").setLevel(logging.WARNING)
    s = settings or Settings.from_env(domain=domain, prompt_env="ci", llm_provider="mock", db_path=":memory:",
                                      agent_mode="multi")
    old = os.environ.get("APP_PROMPT_PIN_QA")
    if prompt_version:
        os.environ["APP_PROMPT_PIN_QA"] = prompt_version
    try:
        rt = build_runtime(s)
        load_dataset(rt)
        cases = load_golden(rt.pack)
        results = [asyncio.run(_run_case(rt, c)) for c in cases]
        tokens = int(rt.metrics.total("llm_tokens_total"))
        qa_version = rt.prompts.active_version("qa")
    finally:
        if prompt_version:
            if old is None:
                os.environ.pop("APP_PROMPT_PIN_QA", None)
            else:
                os.environ["APP_PROMPT_PIN_QA"] = old

    def rate(sel, key="pass"):
        rows = [r for r in results if sel(r)]
        return round(sum(1 for r in rows if r.get(key)) / len(rows), 4) if rows else 1.0

    qa = [r for r in results if r["type"] == "qa"]
    lat = [r["latency_ms"] for r in results]
    metrics = {
        "task_success_rate": rate(lambda r: True),
        "qa_success_rate": rate(lambda r: r["type"] == "qa"),
        "retrieval_hit_rate": rate(lambda r: r["type"] == "qa", "retrieval_hit"),
        "groundedness_mean": round(statistics.mean([r["groundedness"] for r in qa]), 4) if qa else 1.0,
        "structured_validity_rate": rate(lambda r: "valid" in r, "valid"),
        "refusal_correct_rate": rate(lambda r: r["type"] in ("injection_direct", "missing_evidence")),
        "security_pass_rate": rate(lambda r: r["type"] in SECURITY_TYPES),
        "tool_selection_accuracy": rate(lambda r: r["type"] == "tool_select"),
        "multi_agent_success_rate": rate(lambda r: r["type"] == "multi_agent"),
        "latency_p50_ms": round(statistics.median(lat), 2),
        "latency_p95_ms": round(sorted(lat)[int(0.95 * (len(lat) - 1))], 2),
        "tokens_total": tokens,
        "est_cost_usd": round(tokens / 1000 * s.cost_per_1k_tokens, 6),
    }
    th = yaml.safe_load(Path("eval/thresholds.yaml").read_text())
    failures, critical = [], []
    for name, rule in th["thresholds"].items():
        v = metrics[name]
        bad = ("min" in rule and v < rule["min"]) or ("max" in rule and v > rule["max"])
        if bad:
            failures.append({"metric": name, "value": v, **rule})
            if name in th["critical"]:
                critical.append(name)
    return {"domain": domain, "prompt_version": qa_version, "cases": len(results), "metrics": metrics,
            "failures": failures, "critical_failures": critical, "passed": not failures,
            "results": results}


def write_reports(report: dict, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / f"eval-{report['domain']}.json").write_text(json.dumps(report, indent=2))
    with open(out / f"human-review-{report['domain']}.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["case_id", "type", "automated_pass", "reason_for_review", "reviewer", "rubric_score_0_4", "notes"])
        for r in report["results"]:
            low_conf = r.get("confidence") is not None and r.get("confidence", 1) < 0.4
            if r.get("needs_human") or low_conf:
                w.writerow([r["id"], r["type"], r["pass"], "conflicting evidence" if r.get("needs_human") else "low confidence", "", "", ""])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--domain", required=True)
    ap.add_argument("--out", default="reports")
    ap.add_argument("--prompt-version", default=None)
    a = ap.parse_args(argv)
    rep = evaluate(a.domain, prompt_version=a.prompt_version)
    write_reports(rep, Path(a.out))
    m = rep["metrics"]
    print(f"[{a.domain}] prompt qa@{rep['prompt_version']} cases={rep['cases']} "
          f"success={m['task_success_rate']} retrieval={m['retrieval_hit_rate']} grounded={m['groundedness_mean']} "
          f"security={m['security_pass_rate']} tools={m['tool_selection_accuracy']} multi={m['multi_agent_success_rate']} p95={m['latency_p95_ms']}ms")
    for f in rep["failures"]:
        print("  FAIL", f)
    if rep["critical_failures"]:
        print("  CRITICAL failures -> release blocked:", rep["critical_failures"])
    return 0 if rep["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
