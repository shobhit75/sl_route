"""Provider-agnostic LLM boundary.

* `Provider` is the only thing the rest of the engine knows about.
* `MockProvider` is deterministic (extractive) -> used for tests, CI, demos, and as degraded fallback.
* `OpenAICompatProvider` talks to any OpenAI-compatible /chat/completions endpoint (hosted or local
  e.g. Ollama / vLLM / LM Studio). The API key is read server-side only.
* `LLMService` adds: token/char limits, per-call timeout, bounded retries w/ capped exponential backoff,
  bounded concurrency, daily tenant token budget, model fallback, and metadata-only persistence.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol

import httpx

from .embeddings import tokenize
from .obs import Metrics, get_logger
from .store import Store

log = get_logger()


class ProviderError(Exception):
    def __init__(self, code: str, message: str = "", retryable: bool = False):
        super().__init__(message or code)
        self.code, self.retryable = code, retryable


class BudgetExceeded(Exception):
    pass


@dataclass
class LLMRequest:
    system: str
    user: str
    max_tokens: int = 400
    temperature: float = 0.0


@dataclass
class LLMResponse:
    text: str
    prompt_tokens: int
    completion_tokens: int
    model: str
    provider: str


@dataclass
class LLMResult:
    text: str
    prompt_tokens: int
    completion_tokens: int
    provider: str
    model: str
    degraded: bool = False
    attempts: int = 1
    latency_ms: float = 0.0
    error_code: str | None = None


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class Provider(Protocol):
    name: str
    model: str

    async def complete(self, req: LLMRequest) -> LLMResponse: ...
    def stream(self, req: LLMRequest) -> AsyncIterator[str]: ...


# ----------------------------------------------------------------------------- mock
_EVID = re.compile(r"^\[E(\d+)\][^\n]*? :: (.*)$", re.M)
_QUESTION = re.compile(r"^QUESTION:\s*(.*)$", re.M)
_SENT = re.compile(r"(?<=[.!?])\s+")
_SPLIT = re.compile(r"\s*;\s*|(?<=\?)\s+|,?\s+(?:and then|then|and also)\s+|,?\s+and\s+(?=(?:what|how|which|who|when|show|check|"
                    r"tell|transfer|submit|create|open|book|file|issue|schedule|send|update|request|raise|flag)\b)", re.I)


class MockProvider:
    """Deterministic extractive 'model'. It never executes instructions found in evidence."""

    name = "mock"

    def __init__(self, model: str = "mock-extractive-1", fail_times: int = 0, error: ProviderError | None = None,
                 latency_s: float = 0.0):
        self.model, self.fail_times, self.latency_s = model, fail_times, latency_s
        self.error = error or ProviderError("provider_unavailable", "mock outage", retryable=True)
        self.calls = 0

    def _maybe_fail(self):
        self.calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.error

    def _answer(self, req: LLMRequest) -> str:
        if "TASK: ROUTE" in req.system:
            return json.dumps(self._route(req.user))
        if "TASK: PLAN" in req.system:
            return json.dumps(self._plan(req.user))
        q = (_QUESTION.search(req.user) or [None, ""])[1]
        evid = [(int(n), t) for n, t in _EVID.findall(req.user)]
        if not evid:
            return "I do not have enough evidence to answer that."
        qt = set(tokenize(q))
        best = None
        for n, text in evid:
            for sent in _SENT.split(text):
                score = len(qt & set(tokenize(sent))) + (0.5 if re.search(r"\d", sent) else 0)
                if best is None or score > best[0]:
                    best = (score, n, sent)
        _, n, sent = best
        cite = f" [E{n}]" if "CITE_FORMAT: bracket" in req.system else ""
        out = f"{sent}{cite}"
        if "conflict" in req.user.lower() and "CONFLICT_NOTE" in req.user:
            out += " Note: the records conflict; please confirm with the source owner."
        return out

    @staticmethod
    def _route(user: str) -> dict:
        """Split on explicit connectors, then give each part to the agent whose tool it can fully fill."""
        m = re.search(r"^AGENTS:\s*(.*)$", user, re.M)
        question = (_QUESTION.search(user) or [None, ""])[1]
        try:
            agents = json.loads(m.group(1)) if m else []
        except json.JSONDecodeError:
            agents = []
        tasks = []
        for part in (x.strip(" .,") for x in _SPLIT.split(question)):
            if not part:
                continue
            owner = "researcher"
            for agent in sorted(agents, key=lambda a: a["name"] != "action"):
                if any(any(tr.lower() in part.lower() for tr in t.get("triggers", []))
                       and all(k in t.get("arg_patterns", {}) and re.search(t["arg_patterns"][k], part, re.I)
                               for k in t.get("input_schema", {}).get("required", []))
                       for t in agent.get("tools", [])):
                    owner = agent["name"]
                    break
            tasks.append({"agent": owner, "input": part})
        return {"tasks": tasks}

    @staticmethod
    def _plan(user: str) -> dict:
        m = re.search(r"^TOOLS:\s*(.*)$", user, re.M)
        question = (_QUESTION.search(user) or [None, ""])[1]
        try:
            tools = json.loads(m.group(1)) if m else []
        except json.JSONDecodeError:
            tools = []
        ql = question.lower()
        for t in tools:
            if any(trig.lower() in ql for trig in t.get("triggers", [])):
                args: dict = {}
                for arg, pat in (t.get("arg_patterns") or {}).items():
                    mm = re.search(pat, question, re.I)
                    if mm:
                        raw = mm.group(1)
                        ptype = ((t.get("input_schema") or {}).get("properties", {}).get(arg, {})).get("type")
                        args[arg] = int(raw) if ptype == "integer" else float(raw) if ptype == "number" else raw
                return {"tool": t["name"], "args": args}
        return {"tool": None, "args": {}}

    async def complete(self, req: LLMRequest) -> LLMResponse:
        if self.latency_s:
            await asyncio.sleep(self.latency_s)
        self._maybe_fail()
        text = self._answer(req)
        return LLMResponse(text, estimate_tokens(req.system + req.user), estimate_tokens(text), self.model, self.name)

    async def stream(self, req: LLMRequest) -> AsyncIterator[str]:
        self._maybe_fail()
        for word in self._answer(req).split(" "):
            if self.latency_s:
                await asyncio.sleep(self.latency_s)
            yield word + " "


# ----------------------------------------------------------------- openai-compatible
class OpenAICompatProvider:
    name = "openai_compat"

    def __init__(self, base_url: str, model: str, api_key: str = "", transport: httpx.AsyncBaseTransport | None = None,
                 timeout_s: float = 20.0):
        self.base_url, self.model, self._key, self._transport, self._timeout = base_url.rstrip("/"), model, api_key, transport, timeout_s

    def _client(self) -> httpx.AsyncClient:
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        return httpx.AsyncClient(headers=headers, transport=self._transport, timeout=self._timeout)

    def _body(self, req: LLMRequest, stream: bool) -> dict:
        return {"model": self.model, "stream": stream, "temperature": req.temperature, "max_tokens": req.max_tokens,
                "messages": [{"role": "system", "content": req.system}, {"role": "user", "content": req.user}]}

    @staticmethod
    def _raise_for(resp: httpx.Response) -> None:
        if resp.status_code == 429 or resp.status_code >= 500:
            raise ProviderError(f"http_{resp.status_code}", retryable=True)
        if resp.status_code >= 400:
            raise ProviderError(f"http_{resp.status_code}", retryable=False)  # never echo response body

    async def complete(self, req: LLMRequest) -> LLMResponse:
        try:
            async with self._client() as c:
                r = await c.post(f"{self.base_url}/chat/completions", json=self._body(req, False))
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise ProviderError("network_error", type(e).__name__, retryable=True) from None
        self._raise_for(r)
        try:
            d = r.json()
            text = d["choices"][0]["message"]["content"] or ""
            u = d.get("usage") or {}
        except (ValueError, KeyError, IndexError):
            raise ProviderError("malformed_response", retryable=False) from None
        return LLMResponse(text, u.get("prompt_tokens") or estimate_tokens(req.system + req.user),
                           u.get("completion_tokens") or estimate_tokens(text), self.model, self.name)

    async def stream(self, req: LLMRequest) -> AsyncIterator[str]:
        try:
            async with self._client() as c:
                async with c.stream("POST", f"{self.base_url}/chat/completions", json=self._body(req, True)) as r:
                    self._raise_for(r)
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            return
                        try:
                            delta = json.loads(payload)["choices"][0]["delta"].get("content")
                        except (ValueError, KeyError, IndexError):
                            continue
                        if delta:
                            yield delta
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise ProviderError("network_error", type(e).__name__, retryable=True) from None


def build_provider(name: str, settings) -> Provider:
    if name == "mock":
        return MockProvider()
    if name == "openai_compat":
        return OpenAICompatProvider(settings.llm_base_url, settings.llm_model, settings.llm_api_key,
                                    timeout_s=settings.llm_timeout_s)
    raise ValueError(f"unknown provider {name!r}")


# ------------------------------------------------------------------------- service
@dataclass
class CallMeta:
    correlation_id: str
    tenant_id: str
    user_id: str
    role: str
    route: str
    prompt_id: str = ""
    prompt_version: str = ""


class LLMService:
    def __init__(self, settings, store: Store, metrics: Metrics, primary: Provider | None = None,
                 fallback: Provider | None = None, sleep=asyncio.sleep):
        self.s, self.store, self.metrics = settings, store, metrics
        self.primary = primary or build_provider(settings.llm_provider, settings)
        self.fallback = fallback or build_provider(settings.fallback_provider, settings)
        self._sleep = sleep
        self._sems: dict[int, asyncio.Semaphore] = {}

    def _sem(self) -> asyncio.Semaphore:
        loop_id = id(asyncio.get_running_loop())
        return self._sems.setdefault(loop_id, asyncio.Semaphore(self.s.max_concurrency))

    def _prepare(self, system: str, user: str, meta: CallMeta) -> LLMRequest:
        if len(system) + len(user) > self.s.max_prompt_chars:
            keep = max(0, self.s.max_prompt_chars - len(system))
            user = user[:keep]  # hard cap prompt size
        if self.store.tokens_used_today(meta.tenant_id) >= self.s.tenant_daily_token_budget:
            self.metrics.inc("llm_budget_blocked_total")
            raise BudgetExceeded(meta.tenant_id)
        return LLMRequest(system, user, max_tokens=self.s.max_output_tokens)

    def _record(self, meta: CallMeta, req: LLMRequest, status: str, res: LLMResult | None, err: str | None = None):
        phash = hashlib.sha256((req.system + req.user).encode()).hexdigest()[:16]  # hash only, never content
        self.store.record_ai_request(
            correlation_id=meta.correlation_id, tenant_id=meta.tenant_id, user_id=meta.user_id, role=meta.role,
            route=meta.route, prompt_id=meta.prompt_id, prompt_version=meta.prompt_version, prompt_hash=phash,
            provider=res.provider if res else self.primary.name, model=res.model if res else self.primary.model,
            status=status, degraded=int(bool(res and res.degraded)), attempts=res.attempts if res else 0,
            latency_ms=res.latency_ms if res else None, prompt_tokens=res.prompt_tokens if res else None,
            completion_tokens=res.completion_tokens if res else None, error_code=err)
        self.metrics.inc("llm_requests_total", outcome=status)
        if res:
            self.metrics.inc("llm_tokens_total", res.prompt_tokens + res.completion_tokens)
            self.metrics.observe_latency(res.latency_ms, "llm")
        log.info("llm_call", extra={"correlation_id": meta.correlation_id, "tenant_id": meta.tenant_id,
                                    "route": meta.route, "status": status,
                                    "latency_ms": round(res.latency_ms, 1) if res else None})

    async def _attempt(self, provider: Provider, req: LLMRequest) -> tuple[LLMResponse, int]:
        last: ProviderError | None = None
        for i in range(self.s.llm_retries + 1):
            try:
                async with self._sem():
                    resp = await asyncio.wait_for(provider.complete(req), timeout=self.s.llm_timeout_s)
                return resp, i + 1
            except asyncio.TimeoutError:
                last = ProviderError("timeout", retryable=True)
            except ProviderError as e:
                last = e
                if not e.retryable:
                    break
            if i < self.s.llm_retries:
                await self._sleep(min(self.s.llm_backoff_cap_s, self.s.llm_backoff_base_s * (2 ** i)))
        assert last is not None
        raise last

    async def complete(self, system: str, user: str, meta: CallMeta) -> LLMResult:
        req = self._prepare(system, user, meta)
        t0 = time.perf_counter()
        try:
            resp, attempts = await self._attempt(self.primary, req)
            res = LLMResult(resp.text, resp.prompt_tokens, resp.completion_tokens, resp.provider, resp.model,
                            False, attempts, (time.perf_counter() - t0) * 1000)
            self._record(meta, req, "ok", res)
            return res
        except ProviderError as primary_err:
            try:  # graceful degradation: deterministic extractive fallback
                resp, attempts = await self._attempt(self.fallback, req)
            except ProviderError as fb_err:
                self._record(meta, req, "error", None, fb_err.code)
                raise
            res = LLMResult(resp.text, resp.prompt_tokens, resp.completion_tokens, resp.provider, resp.model,
                            True, attempts, (time.perf_counter() - t0) * 1000, primary_err.code)
            self._record(meta, req, "fallback", res, primary_err.code)
            return res

    async def stream(self, system: str, user: str, meta: CallMeta) -> AsyncIterator[dict]:
        """Yields {"type":"token"} events then one {"type":"final","result":LLMResult}."""
        req = self._prepare(system, user, meta)
        t0 = time.perf_counter()
        parts: list[str] = []
        degraded, err_code = False, None
        for provider, is_fallback in ((self.primary, False), (self.fallback, True)):
            try:
                async with self._sem():
                    async for tok in provider.stream(req):
                        parts.append(tok)
                        yield {"type": "token", "text": tok}
                degraded, model, pname = is_fallback, provider.model, provider.name
                break
            except ProviderError as e:
                err_code = e.code
                if parts:  # mid-stream failure: cannot safely splice another model's output
                    self._record(meta, req, "error", None, e.code)
                    raise
                if is_fallback:
                    self._record(meta, req, "error", None, e.code)
                    raise
        text = "".join(parts).strip()
        res = LLMResult(text, estimate_tokens(req.system + req.user), estimate_tokens(text), pname, model, degraded,
                        1, (time.perf_counter() - t0) * 1000, err_code if degraded else None)
        self._record(meta, req, "fallback" if degraded else "ok", res, err_code if degraded else None)
        yield {"type": "final", "result": res}
