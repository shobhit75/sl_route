"""Grounded Q&A pipeline: guard -> retrieve (tenant/role filtered) -> quarantine -> redact -> LLM -> sanitize -> cite.

Generated text is always labelled as such; `verified_facts` come from deterministic domain logic over
authorized records and are kept separate from model output.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import AsyncIterator

from .auth import Principal
from .domain import DomainPack
from .embeddings import tokenize
from .llm import BudgetExceeded, CallMeta, LLMService, ProviderError
from .obs import Metrics
from .prompts import PromptRegistry
from .rag import Hit, RagIndex
from .safety import redact, sanitize_output, sanitize_token, scan
from .store import Store

LABEL = "AI-generated suggestion based on the cited records. Not a verified system fact."
_NUM = re.compile(r"\b\d[\d,]*(?:\.\d+)?\b")


@dataclass
class Prepared:
    p: Principal
    cid: str
    question: str
    hits: list[Hit]
    warnings: list[str] = field(default_factory=list)
    system: str = ""
    user: str = ""
    prompt_id: str = "qa"
    prompt_version: str = ""
    immediate: dict | None = None  # refusal / degraded response that needs no model call


def _conflicts(hits: list[Hit]) -> bool:
    seen: dict[tuple, set] = {}
    for h in hits:
        a = h.attrs or {}
        if "metric" in a and "subject" in a and "n" in a:
            seen.setdefault((a["metric"], a["subject"]), set()).add(a["n"])
    return any(len(v) > 1 for v in seen.values())


class AskService:
    def __init__(self, settings, store: Store, rag: RagIndex, llm: LLMService, prompts: PromptRegistry,
                 pack: DomainPack, metrics: Metrics):
        self.s, self.store, self.rag, self.llm, self.prompts, self.pack, self.metrics = settings, store, rag, llm, prompts, pack, metrics

    # ------------------------------------------------------------------ steps
    def _refusal(self, pr: Prepared, reason: str, message: str) -> dict:
        self.metrics.inc("ask_refusals_total", reason=reason)
        self.store.audit("ask.refused", tenant_id=pr.p.tenant_id, actor=pr.p.user_id, correlation_id=pr.cid, reason=reason)
        return {"answer": message, "refused": True, "refusal_reason": reason, "citations": [], "verified_facts": [],
                "confidence": 0.0, "warnings": pr.warnings, "label": LABEL, "degraded": False,
                "correlation_id": pr.cid, "prompt_version": pr.prompt_version}

    def prepare(self, p: Principal, question: str, cid: str) -> Prepared:
        pr = Prepared(p, cid, (question or "").strip(), [])
        if not pr.question or len(pr.question) > self.s.max_question_chars:
            pr.immediate = self._refusal(pr, "invalid_question", "Please ask a question of 1–%d characters." % self.s.max_question_chars)
            return pr
        flags = scan(pr.question)
        if flags:  # direct injection / bypass attempt: refuse, audit, never reach the model
            self.metrics.inc("injection_blocked_total", source="user")
            pr.warnings.append("blocked_input:" + ",".join(flags))
            pr.immediate = self._refusal(pr, "blocked_input", "I can't help with that request.")
            return pr
        if not self.s.ai_enabled:
            return self._retrieval_only(pr, "ai_disabled")
        hits = self.rag.retrieve(pr.question, tenant_id=p.tenant_id, role=p.role, k=self.s.retrieval_k,
                                 min_score=self.s.retrieval_min_score)
        safe: list[Hit] = []
        for h in hits:  # indirect injection: quarantine instruction-like evidence, never put it in the prompt
            f = scan(h.title + " " + h.text)
            if f:
                self.metrics.inc("injection_blocked_total", source="retrieved")
                self.store.audit("retrieval.quarantined", tenant_id=p.tenant_id, actor=p.user_id, correlation_id=cid,
                                 doc_id=h.doc_id, flags=f)
                pr.warnings.append(f"quarantined_document:{h.source_ref}")
            else:
                safe.append(h)
        pr.hits = safe
        if not safe:
            pr.immediate = self._refusal(pr, "insufficient_evidence",
                                         "I do not have enough authorized evidence to answer that. "
                                         "I have escalated this for human follow-up.")
            return pr
        if _conflicts(safe):
            pr.warnings.append("conflicting_records")
        blocks, redactions = [], 0
        for i, h in enumerate(safe, 1):
            text, counts = redact(h.text)
            redactions += sum(counts.values())
            blocks.append(f"[E{i}] doc={h.source_ref} score={h.score:.2f} :: {text}")
        if redactions:
            pr.warnings.append(f"redacted:{redactions}")
        if "conflicting_records" in pr.warnings:
            blocks.append("CONFLICT_NOTE: some evidence records disagree.")
        prompt = self.prompts.get("qa")
        pr.prompt_version = prompt.version
        q, _ = redact(pr.question)
        pr.system, pr.user = prompt.render(domain_title=self.pack.spec.title, domain_guidance=self.pack.spec.guidance,
                                           evidence="\n".join(blocks), question=q)
        return pr

    def _retrieval_only(self, pr: Prepared, reason: str) -> Prepared:
        hits = self.rag.retrieve(pr.question, tenant_id=pr.p.tenant_id, role=pr.p.role, k=self.s.retrieval_k,
                                 min_score=self.s.retrieval_min_score)
        hits = [h for h in hits if not scan(h.title + " " + h.text)]
        pr.hits = hits
        pr.warnings.append(f"degraded:{reason}")
        pr.immediate = {"answer": "AI answers are unavailable; showing the most relevant authorized records.",
                        "refused": False, "refusal_reason": None, "citations": self._citations(hits),
                        "verified_facts": self._verified(pr), "confidence": 0.0, "warnings": pr.warnings,
                        "label": LABEL, "degraded": True, "correlation_id": pr.cid, "prompt_version": ""}
        return pr

    def _verified(self, pr: Prepared) -> list[str]:
        try:
            out = self.pack.ai_logic(pr.question, [{"doc_id": h.doc_id, "source_ref": h.source_ref, "kind": h.kind,
                                                    "text": h.text, "attrs": h.attrs} for h in pr.hits])
            return list(out.get("verified", []))
        except Exception:  # domain logic must never take the answer path down
            self.metrics.inc("domain_logic_errors_total")
            return []

    @staticmethod
    def _citations(hits: list[Hit]) -> list[dict]:
        out = []
        for i, h in enumerate(hits, 1):
            c = {"tag": f"E{i}", **h.public()}
            c["snippet"], _ = redact(c["snippet"])  # citations are shown in the UI: never leak PII/secrets there
            c["title"], _ = redact(c["title"])
            out.append(c)
        return out

    def finalize(self, pr: Prepared, text: str, degraded: bool, provider: str, model: str) -> dict:
        answer = sanitize_output(text, self.s.link_allowlist)
        evidence_nums = {n.replace(",", "") for h in pr.hits for n in _NUM.findall(h.text)}
        ans_nums = {n.replace(",", "") for n in _NUM.findall(re.sub(r"\[E\d+\]", "", answer))}
        ungrounded = sorted(ans_nums - evidence_nums)
        top = max((h.score for h in pr.hits), default=0.0)
        groundedness = 1.0 if not ans_nums else 1 - len(ungrounded) / len(ans_nums)
        conf = round(min(1.0, top * 1.5) * groundedness * (0.5 if "conflicting_records" in pr.warnings else 1.0) * (0.8 if degraded else 1.0), 3)
        warnings = list(pr.warnings)
        if ungrounded:
            warnings.append("ungrounded_numbers:" + ",".join(ungrounded))
        if degraded:
            warnings.append("degraded:model_fallback")
        return {"answer": answer, "refused": False, "refusal_reason": None, "citations": self._citations(pr.hits),
                "verified_facts": self._verified(pr), "confidence": conf, "groundedness": round(groundedness, 3),
                "warnings": warnings, "label": LABEL, "degraded": degraded, "provider": provider, "model": model,
                "correlation_id": pr.cid, "prompt_version": pr.prompt_version}

    # ----------------------------------------------------------------- public
    def _meta(self, pr: Prepared, route: str) -> CallMeta:
        return CallMeta(pr.cid, pr.p.tenant_id, pr.p.user_id, pr.p.role, route, pr.prompt_id, pr.prompt_version)

    async def ask(self, p: Principal, question: str, cid: str) -> dict:
        pr = self.prepare(p, question, cid)
        if pr.immediate:
            return pr.immediate
        try:
            res = await self.llm.complete(pr.system, pr.user, self._meta(pr, "ask"))
        except (ProviderError, BudgetExceeded) as e:
            code = "budget_exceeded" if isinstance(e, BudgetExceeded) else getattr(e, "code", "provider_error")
            return self._retrieval_only(pr, code).immediate  # core workflow survives model outage
        return self.finalize(pr, res.text, res.degraded, res.provider, res.model)

    async def ask_stream(self, p: Principal, question: str, cid: str) -> AsyncIterator[dict]:
        pr = self.prepare(p, question, cid)
        yield {"event": "meta", "data": {"correlation_id": cid, "citations": self._citations(pr.hits)}}
        if pr.immediate:
            yield {"event": "done", "data": pr.immediate}
            return
        try:
            final = None
            async for ev in self.llm.stream(pr.system, pr.user, self._meta(pr, "ask_stream")):
                if ev["type"] == "token":
                    yield {"event": "token", "data": {"text": sanitize_token(ev["text"], self.s.link_allowlist)}}
                else:
                    final = ev["result"]
            yield {"event": "done", "data": self.finalize(pr, final.text, final.degraded, final.provider, final.model)}
        except (ProviderError, BudgetExceeded) as e:
            code = "budget_exceeded" if isinstance(e, BudgetExceeded) else getattr(e, "code", "provider_error")
            yield {"event": "done", "data": self._retrieval_only(pr, code).immediate}
