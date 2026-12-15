"""Controlled tool gateway (MCP-style contracts).

* Allowlist = the domain pack's declared tools. There is no generic URL/SQL/shell tool.
* Every call: scope check -> argument schema validation -> (write: human approval) -> execute ->
  output schema validation -> injection scan of output strings -> audit event.
* Read tools run immediately (with timeout). Write tools are *proposed*; a different human with
  `tools:approve` executes them, exactly once (idempotent on the approval id).
* `export_mcp_manifest()` emits an MCP-compatible tool list (name/description/inputSchema/annotations).
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass

from .auth import Principal
from .domain import DomainPack, ToolDecl
from .jsonschema_lite import validate
from .safety import scan
from .store import Store, new_id, utcnow


class ToolError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code, self.message = code, message or code


@dataclass
class ToolContext:
    store: Store
    tenant_id: str
    user_id: str
    role: str
    correlation_id: str = ""
    idempotency_key: str = ""


_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tool")


class ToolGateway:
    def __init__(self, pack: DomainPack, store: Store, self_approval: bool = False):
        self.pack, self.store, self.self_approval = pack, store, self_approval
        self.decls: dict[str, ToolDecl] = {t.name: t for t in pack.spec.tools}

    # ---------------------------------------------------------------- discovery
    def allowed_for(self, p: Principal) -> list[ToolDecl]:
        """Least privilege: a principal (and therefore the planner) only ever sees tools its role may call."""
        return [t for t in self.decls.values()
                if p.has(t.scope) and (not t.allowed_roles or p.role in t.allowed_roles)]

    def export_mcp_manifest(self, p: Principal | None = None) -> list[dict]:
        tools = self.allowed_for(p) if p else list(self.decls.values())
        return [{"name": t.name, "description": t.description, "inputSchema": t.input_schema,
                 "outputSchema": t.output_schema,
                 "annotations": {"readOnlyHint": t.kind == "read", "destructiveHint": t.kind == "write",
                                 "idempotentHint": True, "requiredScope": t.scope,
                                 "requiresApproval": t.requires_approval, "timeoutSeconds": t.timeout_s,
                                 "allowedRoles": t.allowed_roles}} for t in tools]

    # ---------------------------------------------------------------- internals
    def _decl(self, name: str, p: Principal) -> ToolDecl:
        decl = self.decls.get(name)
        if decl is None:
            self.store.audit("tool.denied", tenant_id=p.tenant_id, actor=p.user_id, tool=name, reason="not_allowlisted")
            raise ToolError("tool_not_allowed", "tool is not on the allowlist")
        if not p.has(decl.scope):
            self.store.audit("tool.denied", tenant_id=p.tenant_id, actor=p.user_id, tool=name, reason="missing_scope")
            raise ToolError("forbidden", "role lacks the scope required by this tool")
        if decl.allowed_roles and p.role not in decl.allowed_roles:
            self.store.audit("tool.denied", tenant_id=p.tenant_id, actor=p.user_id, tool=name, reason="role_not_allowed")
            raise ToolError("forbidden", "role is not allowed to use this tool")
        return decl

    def _validate_args(self, decl: ToolDecl, args: dict) -> None:
        errs = validate(decl.input_schema, args)
        if errs:
            raise ToolError("invalid_arguments", "; ".join(errs[:5]))

    def _execute(self, decl: ToolDecl, ctx: ToolContext, args: dict) -> dict:
        fn = self.pack.tool_impls[decl.name]
        if decl.kind == "read":
            fut = _POOL.submit(fn, ctx, args)
            try:
                out = fut.result(timeout=decl.timeout_s)
            except FutureTimeout:
                raise ToolError("timeout", f"{decl.name} exceeded {decl.timeout_s}s") from None
        else:
            out = fn(ctx, args)  # writes are atomic DB transactions; run inline so they cannot be orphaned by a timeout
        errs = validate(decl.output_schema, out)
        if errs:
            raise ToolError("invalid_tool_output", "; ".join(errs[:3]))
        flagged = [s for s in _strings(out) if scan(s)]
        if flagged:  # tool output is untrusted too (e.g. free-text fields written by users)
            raise ToolError("tool_output_rejected", "output contained instruction-like content")
        return out

    # ------------------------------------------------------------------ calls
    def propose(self, p: Principal, name: str, args: dict, *, run_id: str | None = None, correlation_id: str = "") -> dict:
        decl = self._decl(name, p)
        self._validate_args(decl, args)
        if decl.kind == "read":
            ctx = ToolContext(self.store, p.tenant_id, p.user_id, p.role, correlation_id)
            out = self._execute(decl, ctx, args)
            self.store.audit("tool.read", tenant_id=p.tenant_id, actor=p.user_id, correlation_id=correlation_id, tool=name)
            return {"status": "executed", "tool": name, "kind": "read", "result": out}
        aid = new_id()
        self.store.execute(
            "INSERT INTO approvals (id, tenant_id, correlation_id, run_id, tool, args, proposed_by, proposed_at, status) "
            "VALUES (?,?,?,?,?,?,?,?, 'pending')",
            (aid, p.tenant_id, correlation_id, run_id, name, json.dumps(args), p.user_id, utcnow()))
        self.store.audit("tool.proposed", tenant_id=p.tenant_id, actor=p.user_id, correlation_id=correlation_id,
                         tool=name, approval_id=aid, args=args)
        return {"status": "pending_approval", "tool": name, "kind": "write", "approval_id": aid}

    def get_approval(self, p: Principal, approval_id: str) -> dict | None:
        row = self.store.one("SELECT * FROM approvals WHERE id=? AND tenant_id=?", (approval_id, p.tenant_id))
        if row:
            row["args"] = json.loads(row["args"])
            row["result"] = json.loads(row["result"]) if row["result"] else None
        return row

    def list_approvals(self, p: Principal, status: str | None = None) -> list[dict]:
        sql, prm = "SELECT id FROM approvals WHERE tenant_id=?", [p.tenant_id]
        if status:
            sql += " AND status=?"
            prm.append(status)
        return [self.get_approval(p, r["id"]) for r in self.store.query(sql + " ORDER BY proposed_at", prm)]

    def decide(self, p: Principal, approval_id: str, approve: bool, rationale: str = "") -> dict:
        if not p.has("tools:approve"):
            self.store.audit("approval.denied", tenant_id=p.tenant_id, actor=p.user_id, approval_id=approval_id)
            raise ToolError("forbidden", "role cannot approve actions")
        with self.store.tx():
            ap = self.get_approval(p, approval_id)
            if ap is None:
                raise ToolError("not_found", "approval not found")  # also covers other tenants' ids
            if ap["status"] != "pending":
                return {"status": ap["status"], "approval_id": approval_id, "result": ap["result"], "replayed": True}
            if ap["proposed_by"] == p.user_id and not self.self_approval:
                raise ToolError("self_approval_forbidden", "the proposer cannot approve their own action")
            decl = self.decls[ap["tool"]]  # tool scope was enforced for the proposer at proposal time
            if not approve:
                self.store.execute("UPDATE approvals SET status='rejected', approver=?, decided_at=?, rationale=? WHERE id=?",
                                   (p.user_id, utcnow(), rationale, approval_id))
                self.store.audit("approval.rejected", tenant_id=p.tenant_id, actor=p.user_id,
                                 correlation_id=ap["correlation_id"], approval_id=approval_id, tool=ap["tool"],
                                 proposed_by=ap["proposed_by"], proposed_args=ap["args"], rationale=rationale)
                return {"status": "rejected", "approval_id": approval_id}
            ctx = ToolContext(self.store, p.tenant_id, ap["proposed_by"], p.role, ap["correlation_id"] or "", approval_id)
            try:
                result = self._execute(decl, ctx, ap["args"])
            except ToolError as e:
                self.store.execute("UPDATE approvals SET status='failed', approver=?, decided_at=?, rationale=? WHERE id=?",
                                   (p.user_id, utcnow(), e.code, approval_id))
                self.store.audit("approval.execution_failed", tenant_id=p.tenant_id, actor=p.user_id,
                                 approval_id=approval_id, tool=ap["tool"], error=e.code)
                return {"status": "failed", "approval_id": approval_id, "error": e.code}
            self.store.execute(
                "UPDATE approvals SET status='executed', approver=?, decided_at=?, rationale=?, result=? WHERE id=?",
                (p.user_id, utcnow(), rationale, json.dumps(result, default=str), approval_id))
            self.store.audit("approval.approved", tenant_id=p.tenant_id, actor=p.user_id,
                             correlation_id=ap["correlation_id"], approval_id=approval_id, tool=ap["tool"],
                             proposed_by=ap["proposed_by"], proposed_args=ap["args"], result=result)
            return {"status": "executed", "approval_id": approval_id, "result": result}

    def compensate(self, p: Principal, approval_id: str) -> dict:
        """Recovery path for an executed write: domain-specific compensator, else cancel the recorded action."""
        if not p.has("tools:approve"):
            raise ToolError("forbidden", "role cannot compensate actions")
        with self.store.tx():
            ap = self.get_approval(p, approval_id)
            if not ap or ap["status"] != "executed":
                raise ToolError("not_compensable", "only executed actions can be compensated")
            if ap["compensated"]:
                return {"status": "already_compensated", "approval_id": approval_id}
            comp = self.pack.compensators.get(ap["tool"])
            ctx = ToolContext(self.store, p.tenant_id, p.user_id, p.role, ap["correlation_id"] or "", approval_id)
            out = comp(ctx, ap["args"], ap["result"]) if comp else {}
            self.store.cancel_action(p.tenant_id, ap["result"].get("action_id", ""))  # always mark the action cancelled
            self.store.execute("UPDATE approvals SET compensated=1 WHERE id=?", (approval_id,))
            self.store.audit("approval.compensated", tenant_id=p.tenant_id, actor=p.user_id, approval_id=approval_id,
                             tool=ap["tool"], outcome=out)
            return {"status": "compensated", "approval_id": approval_id, "outcome": out}


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)
