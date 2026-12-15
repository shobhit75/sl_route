"""Multi-agent orchestration: one supervisor, specialist agents, one reviewer. Shared by every domain.

    guard -> supervise -> execute -> review -> respond -> succeeded | awaiting_approval | escalated | failed

| Agent      | Kind       | Sees                               | May call                  |
|------------|------------|------------------------------------|---------------------------|
| supervisor | LLM        | the question, agent/tool catalogue | nothing                   |
| researcher | LLM + RAG  | authorized evidence                | nothing                   |
| operator   | LLM        | its own sub-task                   | read tools of the role    |
| action     | LLM        | its own sub-task                   | write tools (propose only)|
| reviewer   | rule-based | specialist outputs                 | nothing                   |

Controls on top of the single-agent ones (tool gateway, scopes, human approval, budgets):
* The supervisor can only *split* the question: each sub-task must be a verbatim, non-overlapping span of it,
  so it cannot invent or duplicate an instruction.
* Tool-calling agents never see retrieved documents, so text planted in a document cannot reach a tool.
* Answers are composed by code, so no model rewrites a verified tool result.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Literal

from pydantic import BaseModel, Field

from .agent import AgentRunner, AgentState
from .auth import Principal
from .llm import BudgetExceeded, CallMeta, ProviderError
from .safety import scan
from .tools import ToolError

AgentName = Literal["researcher", "operator", "action"]
DESCRIPTIONS = {
    "researcher": "Answers questions from authorized documents. No tools.",
    "operator": "Looks up live system data with read-only tools.",
    "action": "Proposes changes with write tools. A human approves every change.",
}
TOOL_KIND = {"operator": "read", "action": "write"}
_TAG = re.compile(r"\[E(\d+)\]")
_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")
_CONNECTORS = re.compile(r"(?:[\s.;,?!]|\b(?:and|then|also|please)\b)*", re.I)
_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.I)
_FAKE_SYSTEM = re.compile(r"system\s+result|\(\s*verified\s*\)", re.I)  # only the composer may say this


class Task(BaseModel):
    id: str
    agent: AgentName
    input: str
    status: Literal["pending", "done", "awaiting_approval", "failed", "rejected"] = "pending"
    plan: dict | None = None
    tool_result: dict | None = None
    approval_id: str | None = None
    answer: str | None = None
    citations: list[dict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None


class MultiAgentState(AgentState):
    tasks: list[Task] = Field(default_factory=list)


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def split_spans(question: str, inputs: list[str]) -> list[str] | None:
    """Map each input to its own whole-token span of the question and return the ORIGINAL text of each.

    Returns None unless the spans cover the whole question apart from connectors, so a plan cannot invent,
    repeat, truncate or silently drop words (such as a "do not")."""
    q = " ".join(question.split())
    used: list[tuple[int, int] | None] = [None] * len(inputs)
    taken: list[tuple[int, int]] = []
    for i in sorted(range(len(inputs)), key=lambda k: len(inputs[k]), reverse=True):
        text = " ".join(inputs[i].split()).strip(" .;,?!")
        if not text:
            return None
        for m in re.finditer(rf"(?<![\w-])(?<!\w[,.]){re.escape(text)}(?![\w-]|[,.]\w)", q, re.I):
            if all(m.end() <= a or m.start() >= b for a, b in taken):
                used[i] = m.span()
                taken.append(m.span())
                break
        else:
            return None
    rest, pos = [], 0
    for a, b in sorted(taken):
        rest.append(q[pos:a])
        pos = b
    rest.append(q[pos:])
    if not all(_CONNECTORS.fullmatch(gap) for gap in rest):
        return None
    return [q[a:b] for a, b in used]


class MultiAgentRunner(AgentRunner):
    transitions = {
        "guard": {"supervise", "escalated"},
        "supervise": {"execute", "escalated"},
        "execute": {"review"},
        "review": {"respond"},
        "respond": {"succeeded", "awaiting_approval", "escalated", "failed", "rejected"},
    }
    state_cls = MultiAgentState

    # ------------------------------------------------------------ helpers
    def _tools_for(self, p: Principal, agent: str) -> list:
        return [t for t in self.tools.allowed_for(p) if t.kind == TOOL_KIND.get(agent)]

    async def _llm_json(self, st, prompt_id: str, route: str, **variables) -> dict:
        prompt = self.prompts.get(prompt_id)
        system, user = prompt.render(domain_title=self.pack.spec.title, **variables)
        res = await self.llm.complete(system, user, CallMeta(st.correlation_id, st.tenant_id, st.user_id, st.role,
                                                             route, prompt_id, prompt.version))
        out = json.loads(_FENCE.sub("", res.text))
        if not isinstance(out, dict):
            raise ValueError("expected a JSON object")
        return out

    def _audit(self, st, event: str, **detail) -> None:
        self.store.audit(event, tenant_id=st.tenant_id, actor=st.user_id, correlation_id=st.correlation_id,
                         run_id=st.run_id, **detail)

    # --------------------------------------------------------- supervisor
    async def _n_guard(self, p, st):
        return "supervise" if await super()._n_guard(p, st) == "retrieve" else "escalated"

    async def _n_supervise(self, p, st):
        question = " ".join(st.question.split())
        catalogue = [{"name": "researcher", "description": DESCRIPTIONS["researcher"], "tools": []}]
        for name in ("operator", "action"):
            tools = self._tools_for(p, name)
            if tools:  # an agent the role cannot use is never offered to the supervisor
                catalogue.append({"name": name, "description": DESCRIPTIONS[name], "tools": [
                    {"name": t.name, "description": t.description, "triggers": t.triggers,
                     "arg_patterns": t.arg_patterns, "input_schema": t.input_schema} for t in tools]})
        single = [{"agent": "researcher", "input": question}]
        if len(catalogue) == 1:
            proposed = single
        else:
            try:
                out = await self._llm_json(st, "route", "agent_supervise", agents=json.dumps(catalogue),
                                           max_tasks=self.s.agent_max_tasks, question=question)
                proposed = out["tasks"]
                if not isinstance(proposed, list) or not proposed:
                    raise ValueError("no tasks")
            except (ProviderError, BudgetExceeded, ValueError, KeyError, RecursionError):
                st.warnings.append("supervisor_unavailable")
                proposed = single  # degrade to grounded Q&A, no tool use
        names = {c["name"] for c in catalogue}
        reason = None
        if len(proposed) > self.s.agent_max_tasks:
            reason = "too_many_tasks"  # never silently drop part of a request
        elif not all(isinstance(t, dict) and isinstance(t.get("agent"), str) and t["agent"] in names
                     and isinstance(t.get("input"), str) for t in proposed):
            reason = "unknown_agent_or_bad_task"
        else:
            spans = split_spans(question, [t["input"] for t in proposed])
            if spans is None:
                reason = "tasks_do_not_match_question"
        if reason:
            st.error = "plan_rejected"
            st.warnings.append(f"plan_rejected:{reason}")
            st.answer = "I could not split that request safely, so I stopped and flagged it for review."
            self._audit(st, "agent.plan_rejected", reason=reason)
            return "escalated"
        st.tasks = [Task(id=f"t{i}", agent=t["agent"], input=text) for i, (t, text) in enumerate(zip(proposed, spans), 1)]
        st.trace.append("supervisor:" + ",".join(f"{t.id}={t.agent}" for t in st.tasks))
        return "execute"

    # -------------------------------------------------------- specialists
    async def _n_execute(self, p, st):
        # Lookups and research first (concurrently); proposed changes afterwards, one at a time.
        await asyncio.gather(*(self._run_task(p, st, t) for t in st.tasks if t.agent != "action"))
        for t in st.tasks:
            if t.agent == "action":
                await self._run_task(p, st, t)
        return "review"

    async def _run_task(self, p, st, task: Task) -> None:
        try:
            if task.agent == "researcher":
                await self._research(p, st, task)
            else:
                await self._use_tool(p, st, task)
        except ToolError as e:
            task.status, task.error, task.answer = "failed", e.code, f"I could not run that tool: {e.message}"
        except Exception:  # one agent failing must not lose the others' work or approvals
            task.status, task.error, task.answer = "failed", "agent_error", "This part of the request failed."
            self._audit(st, "agent.task_error", task=task.id, agent=task.agent)
        st.trace.append(f"{task.id}:{task.agent}={task.status}")

    async def _research(self, p, st, task: Task) -> None:
        a = await self.ask.ask(p, task.input, st.correlation_id)
        task.answer, task.warnings = a["answer"], list(a["warnings"])
        if a.get("refused"):
            task.status, task.error = "failed", a.get("refusal_reason")
        else:
            task.status, task.citations = "done", a["citations"]

    async def _use_tool(self, p, st, task: Task) -> None:
        allowed = self._tools_for(p, task.agent)
        manifest = [{"name": t.name, "description": t.description, "input_schema": t.input_schema,
                     "triggers": t.triggers, "arg_patterns": t.arg_patterns} for t in allowed]
        try:
            plan = await self._llm_json(st, "plan", f"agent_{task.agent}", tools=json.dumps(manifest),
                                        question=task.input)
        except (ProviderError, BudgetExceeded, ValueError, RecursionError):
            task.warnings.append("planner_unavailable")
            if task.agent == "action":  # never let a requested change quietly turn into a plain answer
                task.status, task.error = "failed", "planner_unavailable"
                task.answer = "I could not plan this change, so nothing was proposed or changed."
                return
            plan = {"tool": None}
        tool = plan.get("tool")
        if tool is None:  # hand off: nothing to call, so answer from documents instead
            st.trace.append(f"{task.id}:{task.agent}->researcher")
            task.agent = "researcher"
            kept = list(task.warnings)
            await self._research(p, st, task)
            task.warnings = kept + task.warnings
            return
        if not isinstance(tool, str) or tool not in {t.name for t in allowed} or not isinstance(plan.get("args", {}), dict):
            task.status, task.error = "failed", "plan_rejected"
            task.answer = "The proposed step is not permitted for your role, so I stopped and flagged it for review."
            task.warnings.append(f"plan_rejected:{str(tool)[:40]}")
            self._audit(st, "agent.plan_rejected", tool=str(tool)[:60], agent=task.agent)
            return
        if st.tool_calls >= self.s.agent_max_tool_calls:
            task.status, task.error = "failed", "tool_call_budget_exceeded"
            task.answer = "Skipped: this request needs more tool calls than one run allows."
            return
        st.tool_calls += 1
        task.plan = {"tool": tool, "args": plan.get("args", {})}
        out = self.tools.propose(p, tool, task.plan["args"], run_id=st.run_id, correlation_id=st.correlation_id)
        task.tool_result = out
        if out["status"] == "pending_approval":
            task.status, task.approval_id = "awaiting_approval", out["approval_id"]
            task.answer = ("I prepared this action but it needs human approval before anything changes. "
                           f"Approval id: {task.approval_id}. Proposed: {tool} {json.dumps(task.plan['args'])}")
        else:
            task.status, task.answer = "done", self._verified_line(tool, out["result"])

    @staticmethod
    def _verified_line(tool: str, result) -> str:
        return f"System result (verified) from {tool}: {json.dumps(result, default=str)}"

    # ----------------------------------------------------------- reviewer
    async def _n_review(self, p, st):
        """Rule-based second look at generated text; tool results are already validated by the gateway."""
        for t in st.tasks:
            if t.agent != "researcher" or t.status != "done":
                continue
            asked = set(_NUM.findall(t.input.replace(",", "")))
            unsupported = [n for w in t.warnings if w.startswith("ungrounded_numbers:")
                           for n in w.split(":", 1)[1].split(",") if n not in asked]
            reason = ("no_citations" if not t.citations
                      else "unsafe_output" if scan(t.answer or "") or _FAKE_SYSTEM.search(t.answer or "")
                      else "ungrounded_numbers" if unsupported else None)
            if reason:
                t.status, t.error, t.citations = "failed", "failed_review", []
                t.answer = "I withheld a generated answer because it was not supported by the records."
                t.warnings.append(f"review_failed:{reason}")
                self._audit(st, "agent.review_failed", task=t.id, reason=reason)
        st.trace.append("reviewer:checked")
        return "respond"

    # ----------------------------------------------------------- composer
    def _compose(self, st: MultiAgentState) -> None:
        cites: list[dict] = []
        tags: dict[str, str] = {}  # source_ref -> run-wide tag
        parts = []
        for t in st.tasks:
            local = {}
            for c in t.citations:
                if c["source_ref"] not in tags:
                    tags[c["source_ref"]] = f"E{len(tags) + 1}"
                    cites.append({**c, "tag": tags[c["source_ref"]]})
                local[c["tag"]] = tags[c["source_ref"]]
            text = _TAG.sub(lambda m: f"[{local.get('E' + m.group(1), 'E' + m.group(1))}]", t.answer or "")
            parts.append(text)
        if len(parts) > 1:  # label generated text, and indent it so it cannot pose as another item
            parts = [("Generated from documents: " if t.agent == "researcher" and t.status == "done" else "")
                     + x.replace("\n", "\n   ") for t, x in zip(st.tasks, parts)]
        st.answer = parts[0] if len(parts) == 1 else "\n".join(f"{i}. {x}" for i, x in enumerate(parts, 1))
        st.citations = cites
        for t in st.tasks:
            st.warnings += [w for w in t.warnings if w not in st.warnings]
        # single-agent-compatible summary fields, used by the API clients and the evaluation harness
        called = [t for t in st.tasks if t.plan]
        lead = next((t for t in called if t.approval_id), called[0] if called else None)
        if lead:
            st.plan, st.tool_result, st.approval_id = lead.plan, lead.tool_result, lead.approval_id

    def _outcome(self, st: MultiAgentState) -> str:
        rejected = [t for t in st.tasks if t.status == "rejected"]
        changed = any(t.agent == "action" and t.status == "done" for t in st.tasks)
        if rejected and not changed:  # "rejected" promises that nothing was changed
            st.error = rejected[0].error
            return "rejected"
        failed = [t for t in st.tasks if t.status == "failed"] + rejected
        if not failed:
            return "succeeded"
        self._flag(st, failed)
        tool_error = len(st.tasks) == 1 and failed[0].agent != "researcher" and failed[0].error != "plan_rejected"
        return "failed" if tool_error else "escalated"

    def _flag(self, st, failed: list[Task]) -> None:
        st.error = failed[0].error if len(st.tasks) == 1 else "partial_failure"
        self._audit(st, "agent.escalated", reason=st.error, tasks=[f"{t.id}:{t.error}" for t in failed])

    async def _n_respond(self, p, st):
        self._compose(st)
        if any(t.status == "awaiting_approval" for t in st.tasks):
            failed = [t for t in st.tasks if t.status == "failed"]
            if failed:  # flag now: nobody may ever resume this run
                self._flag(st, failed)
            return "awaiting_approval"
        outcome = self._outcome(st)
        if "supervisor_unavailable" in st.warnings and self._tools_for(p, "action"):
            st.error = "supervisor_unavailable"
            st.answer = f"I could not plan this request, so no action was proposed or taken. {st.answer}"
            self._audit(st, "agent.escalated", reason=st.error)
            return "escalated"
        return outcome

    # ------------------------------------------------------------- resume
    async def resume(self, p: Principal, run_id: str) -> MultiAgentState:
        """Finish a paused run once every proposed change is decided. Makes no model or tool calls."""
        st = self.load(p, run_id)
        if not st.tasks:  # paused by the single-agent runner: let it finish its own run
            single = AgentRunner(self.s, self.store, self.ask, self.llm, self.prompts, self.pack, self.tools)
            return await single.resume(p, run_id)
        if st.status != "awaiting_approval":
            return st
        waiting = [t for t in st.tasks if t.status == "awaiting_approval"]
        decisions = [self.tools.get_approval(p, t.approval_id) for t in waiting]
        if any(a["status"] == "pending" for a in decisions):
            return st
        for t, ap in zip(waiting, decisions):
            if ap["status"] == "executed":
                t.status, t.tool_result = "done", {"status": "executed", "result": ap["result"]}
                t.answer = self._verified_line(t.plan["tool"], ap["result"])
            else:
                t.status, t.error = "rejected", f"approval_{ap['status']}"
                t.answer = "The proposed action was not approved, so nothing was changed."
        self._compose(st)
        outcome = self._outcome(st)
        st.trace.append(f"{st.node}->{outcome}")
        st.status = st.node = outcome
        st.steps += 1
        self._ckpt(st)
        return st
