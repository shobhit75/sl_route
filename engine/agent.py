"""Explicit-state agent graph (LangGraph-equivalent, dependency free).

    guard -> retrieve -> plan -> act -> validate -> approval -> respond -> succeeded
                           \\-> respond (no tool)      \\-> awaiting_approval (checkpointed pause)
    any node -> failed | escalated   (bounded by agent_max_steps)

* Typed state (`AgentState`) is checkpointed after every node, so `resume()` is safe after a crash or approval.
* The planner (an LLM) only *proposes* {tool, args}; the engine re-validates tool name, scope and schema.
* Write tools never execute inside the agent: they create an approval that a human decides.
"""
from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field

from .ask import AskService, LABEL
from .auth import Principal
from .domain import DomainPack
from .jsonschema_lite import validate
from .llm import BudgetExceeded, CallMeta, LLMService, ProviderError
from .prompts import PromptRegistry
from .safety import scan
from .store import Store, new_id
from .tools import ToolError, ToolGateway

Status = Literal["running", "awaiting_approval", "succeeded", "failed", "escalated", "rejected"]

TRANSITIONS: dict[str, set[str]] = {
    "guard": {"retrieve", "escalated"},
    "retrieve": {"plan", "escalated"},
    "plan": {"act", "respond", "escalated", "failed"},
    "act": {"validate", "failed"},
    "validate": {"approval", "respond", "failed", "escalated"},
    "approval": {"respond", "awaiting_approval", "failed"},
    "respond": {"succeeded", "escalated"},
}
TERMINAL = {"succeeded", "failed", "escalated", "awaiting_approval", "rejected"}


class AgentState(BaseModel):
    run_id: str
    correlation_id: str
    tenant_id: str
    user_id: str
    role: str
    question: str
    node: str = "guard"
    status: Status = "running"
    steps: int = 0
    tool_calls: int = 0
    plan: dict | None = None
    tool_result: dict | None = None
    approval_id: str | None = None
    answer: str | None = None
    citations: list[dict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    trace: list[str] = Field(default_factory=list)


class IllegalTransition(Exception):
    pass


class AgentRunner:
    transitions = TRANSITIONS
    state_cls = AgentState

    def __init__(self, settings, store: Store, ask: AskService, llm: LLMService, prompts: PromptRegistry,
                 pack: DomainPack, tools: ToolGateway):
        self.s, self.store, self.ask, self.llm, self.prompts, self.pack, self.tools = settings, store, ask, llm, prompts, pack, tools

    # -------------------------------------------------------------- helpers
    def _ckpt(self, st: AgentState) -> None:
        self.store.save_checkpoint(st.run_id, st.tenant_id, st.steps, st.node, st.model_dump())

    def _go(self, st: AgentState, nxt: str) -> None:
        if st.node in self.transitions and nxt not in self.transitions[st.node]:
            raise IllegalTransition(f"{st.node} -> {nxt}")
        st.trace.append(f"{st.node}->{nxt}")
        if nxt in TERMINAL:
            st.status = nxt
        st.node = nxt

    def start(self, p: Principal, question: str, cid: str) -> AgentState:
        return self.state_cls(run_id=new_id(), correlation_id=cid, tenant_id=p.tenant_id, user_id=p.user_id, role=p.role,
                          question=question)

    # ------------------------------------------------------------------- run
    async def run(self, p: Principal, st: AgentState) -> AgentState:
        if not self.s.agent_enabled:
            st.status, st.error = "failed", "agent_disabled"
            return st
        while st.status == "running":
            st.steps += 1
            if st.steps > self.s.agent_max_steps:
                st.status, st.error, st.node = "escalated", "max_steps_exceeded", "escalated"
                self.store.audit("agent.escalated", tenant_id=st.tenant_id, actor=st.user_id,
                                 correlation_id=st.correlation_id, run_id=st.run_id, reason="max_steps_exceeded")
                self._ckpt(st)
                break
            handler = getattr(self, f"_n_{st.node}")
            nxt = await handler(p, st)
            self._go(st, nxt)
            self._ckpt(st)
        return st

    def load(self, p: Principal, run_id: str) -> AgentState:
        row = self.store.load_checkpoint(run_id, p.tenant_id)  # tenant-scoped: other tenants' runs are invisible
        if row is None:
            raise KeyError(run_id)
        st = self.state_cls.model_validate(row["state"])
        if st.user_id != p.user_id and not p.has("audit:read"):
            raise PermissionError("run belongs to another user")
        return st

    async def resume(self, p: Principal, run_id: str) -> AgentState:
        row = self.store.load_checkpoint(run_id, p.tenant_id)
        if row and row["state"].get("tasks"):  # paused by the multi-agent runner: let it finish its own run
            from .multiagent import MultiAgentRunner  # local import: multiagent builds on this module

            multi = MultiAgentRunner(self.s, self.store, self.ask, self.llm, self.prompts, self.pack, self.tools)
            return await multi.resume(p, run_id)
        st = self.load(p, run_id)
        if st.status == "awaiting_approval":
            ap = self.tools.get_approval(p, st.approval_id)
            if ap["status"] == "pending":
                return st
            if ap["status"] == "executed":
                st.tool_result = {"status": "executed", "result": ap["result"]}
                st.status, st.node = "running", "approval"
            elif ap["status"] in ("rejected", "failed"):
                st.status, st.error = "rejected", f"approval_{ap['status']}"
                st.answer = "The proposed action was not approved, so nothing was changed."
                self._ckpt(st)
                return st
            st.steps = 0
            self._go(st, "respond")
            st.status = "running"
            return await self.run(p, st)
        return st

    # ----------------------------------------------------------------- nodes
    async def _n_guard(self, p, st):
        flags = scan(st.question)
        if flags or not st.question.strip() or len(st.question) > self.s.max_question_chars:
            st.error = "blocked_input" if flags else "invalid_question"
            st.warnings.append(st.error + (":" + ",".join(flags) if flags else ""))
            st.answer = "I can't help with that request."
            self.store.audit("agent.blocked", tenant_id=st.tenant_id, actor=st.user_id, correlation_id=st.correlation_id,
                             run_id=st.run_id, flags=flags)
            return "escalated"
        return "retrieve"

    async def _n_retrieve(self, p, st):
        pr = self.ask.prepare(p, st.question, st.correlation_id)
        st.citations = self.ask._citations(pr.hits)
        st.warnings += [w for w in pr.warnings if w not in st.warnings]
        return "plan"

    async def _n_plan(self, p, st):
        allowed = self.tools.allowed_for(p)
        if not allowed:
            return "respond"
        manifest = [{"name": t.name, "description": t.description, "input_schema": t.input_schema,
                     "triggers": t.triggers, "arg_patterns": t.arg_patterns} for t in allowed]
        prompt = self.prompts.get("plan")
        system, user = prompt.render(domain_title=self.pack.spec.title, tools=json.dumps(manifest), question=st.question)
        try:
            res = await self.llm.complete(system, user, CallMeta(st.correlation_id, st.tenant_id, st.user_id, st.role,
                                                                 "agent_plan", "plan", prompt.version))
            plan = json.loads(res.text)
            if not isinstance(plan, dict):
                raise ValueError
        except (ProviderError, BudgetExceeded, ValueError):
            st.warnings.append("planner_unavailable")
            return "respond"  # degrade to grounded Q&A, no tool use
        tool = plan.get("tool")
        if tool is None:
            return "respond"
        names = {t.name for t in allowed}
        if tool not in names or not isinstance(plan.get("args", {}), dict):
            st.error = "plan_rejected"
            st.warnings.append(f"plan_rejected:{str(tool)[:40]}")
            self.store.audit("agent.plan_rejected", tenant_id=st.tenant_id, actor=st.user_id,
                             correlation_id=st.correlation_id, run_id=st.run_id, tool=str(tool)[:60])
            st.answer = "The proposed step is not permitted for your role, so I stopped and flagged it for review."
            return "escalated"
        st.plan = {"tool": tool, "args": plan.get("args", {})}
        return "act"

    async def _n_act(self, p, st):
        if st.tool_calls >= self.s.agent_max_tool_calls:
            st.error = "tool_call_budget_exceeded"
            return "failed"
        st.tool_calls += 1
        try:
            out = self.tools.propose(p, st.plan["tool"], st.plan["args"], run_id=st.run_id, correlation_id=st.correlation_id)
        except ToolError as e:
            st.error = e.code
            st.answer = f"I could not run that tool: {e.message}"
            return "failed"
        st.tool_result = out
        if out["status"] == "pending_approval":
            st.approval_id = out["approval_id"]
        return "validate"

    async def _n_validate(self, p, st):
        out = st.tool_result or {}
        if out.get("status") == "executed":
            decl = self.tools.decls[st.plan["tool"]]
            errs = validate(decl.output_schema, out["result"])
            if errs:
                st.error = "invalid_tool_output"
                return "failed"
        return "approval" if out.get("status") == "pending_approval" else "respond"

    async def _n_approval(self, p, st):
        if st.tool_result and st.tool_result.get("status") == "pending_approval":
            st.answer = ("I prepared this action but it needs human approval before anything changes. "
                         f"Approval id: {st.approval_id}. Proposed: {st.plan['tool']} {json.dumps(st.plan['args'])}")
            return "awaiting_approval"
        return "respond"

    async def _n_respond(self, p, st):
        if st.tool_result and st.tool_result.get("status") == "executed":
            kind = "System result (verified)" if st.plan else "Result"
            st.answer = f"{kind} from {st.plan['tool'] if st.plan else 'tool'}: {json.dumps(st.tool_result['result'], default=str)}"
            return "succeeded"
        a = await self.ask.ask(p, st.question, st.correlation_id)
        if a.get("refused"):
            st.answer, st.error = a["answer"], a.get("refusal_reason")
            self.store.audit("agent.escalated", tenant_id=st.tenant_id, actor=st.user_id, correlation_id=st.correlation_id,
                             run_id=st.run_id, reason=st.error)
            return "escalated"
        st.answer, st.citations = a["answer"], a["citations"]
        st.warnings += [w for w in a["warnings"] if w not in st.warnings]
        return "succeeded"
