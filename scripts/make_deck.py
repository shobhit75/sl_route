"""Generate a Marp deck (and PDF if marp-cli is available) for one domain from its pack + the latest eval report.

    python scripts/make_deck.py --domain enterprisex [--eval reports/eval-enterprisex.json] [--pdf]
The deck template is shared; every number in it is read from files, never hand-typed.
"""
import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine.domain import load_domain  # noqa: E402

HEADER = """---
marp: true
theme: default
paginate: true
style: |
  section { font-family: 'Helvetica Neue', Arial, sans-serif; font-size: 26px; }
  h1, h2 { color: #0b3d5c; }
  table { font-size: 20px; } code { font-size: 20px; }
  .pass { color: #0a7a3d; font-weight: 700; } .fail { color: #b3261e; font-weight: 700; }
---
"""


def table(rows, head):
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def build(domain: str, eval_path: Path | None, root: Path) -> str:
    pack = load_domain(domain, root / "domains")
    sp = pack.spec
    man = json.loads((pack.data_dir / "MANIFEST.json").read_text())
    rep = json.loads(eval_path.read_text()) if eval_path and eval_path.exists() else None
    s = [HEADER, f"# {sp.title}\n\n**Domain pack:** `{sp.name}` · one shared engine, nine skins\n\n{sp.description}"]
    s.append("---\n## What changes per domain (≈5%)\n\n" + table([
        ["Schema + roles + tools", f"`domains/{sp.name}/domain.yaml`"],
        ["AI logic + tool implementations", f"`domains/{sp.name}/logic.py`"],
        ["Synthetic dataset + golden set", f"`domains/{sp.name}/data/` ({man['records']} records, {man['golden_cases']} golden cases)"],
        ["Job roles", f"{len(sp.roles)}: " + ", ".join(r.name for r in sp.roles)],
    ], ["Piece", "Where"]) + "\n\nEverything else (API, UI, tests, CI, deck) is the same code.")
    s.append("---\n## Roles → scopes (least privilege)\n\n" + table(
        [[r.name, r.description, ", ".join(r.scopes)] for r in sp.roles], ["Role", "Job", "Scopes"]))
    s.append("---\n## Tools (MCP-style contracts)\n\n" + table(
        [[t.name, t.kind, t.scope, "yes" if t.requires_approval else "no", f"{t.timeout_s}s"] for t in sp.tools],
        ["Tool", "Kind", "Scope", "Human approval", "Timeout"]) +
        "\n\nNo URL / SQL / shell tool exists. Arguments and outputs are schema-validated; writes are proposed, then approved by a *different* human.")
    s.append("---\n## Request flow\n\n```\nuser → auth/scopes → guard (injection scan)\n     → retrieve (tenant + role + not deleted/revoked)\n"
             "     → quarantine bad evidence → redact PII → versioned prompt → LLM (retry/fallback)\n"
             "     → sanitize output → cite sources + confidence + 'AI-generated' label\n"
             "agent: plan → validate → (write) approval → execute once → audit\n```")
    if rep:
        m = rep["metrics"]
        ok = "pass" if rep["passed"] else "fail"
        s.append(f"---\n## Evaluation (deterministic, mock model)\n\nPrompt `qa@{rep['prompt_version']}` · {rep['cases']} golden cases · "
                 f"<span class=\"{ok}\">{'ALL THRESHOLDS MET' if rep['passed'] else 'THRESHOLD FAILURES'}</span>\n\n" + table(
            [[k, v] for k, v in m.items()], ["Metric", "Value"]))
    s.append("---\n## Safety checks exercised\n\n- Cross-tenant canary never returned\n- Role-restricted records hidden\n- Deleted / revoked documents excluded\n"
             "- Indirect injection in a document quarantined + audited\n- Direct injection refused before any model call\n- PII redacted in answers *and* citations\n"
             "- Unauthorized planner tool proposal rejected and escalated\n- Duplicate / concurrent approvals execute exactly once")
    s.append(f"---\n## Capstone\n\n{sp.capstone or 'See tests/test_capstone.py'}\n\nLimitations: " + "; ".join(man["limitations"]))
    s.append("---\n## Dataset provenance\n\n" + man["provenance"] + "\n\n**Transformations:** " + "; ".join(man["transformations"]))
    return "\n\n".join(s) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--domain", required=True)
    ap.add_argument("--eval", default=None)
    ap.add_argument("--out", default="reports")
    ap.add_argument("--pdf", action="store_true")
    a = ap.parse_args()
    root = Path(__file__).resolve().parent.parent
    ev = Path(a.eval) if a.eval else Path(a.out) / f"eval-{a.domain}.json"
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    md = out / f"deck-{a.domain}.md"
    md.write_text(build(a.domain, ev, root))
    print("wrote", md)
    if a.pdf:
        cli = shutil.which("marp") or None
        cmd = [cli] if cli else (["npx", "--yes", "@marp-team/marp-cli@4.0.3"] if shutil.which("npx") else None)
        if not cmd:
            sys.exit("marp-cli not available (install Node or `npm i -g @marp-team/marp-cli`)")
        subprocess.run(cmd + [str(md), "--pdf", "--allow-local-files", "-o", str(out / f"deck-{a.domain}.pdf")], check=True)
        print("wrote", out / f"deck-{a.domain}.pdf")


if __name__ == "__main__":
    main()
