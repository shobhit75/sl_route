"""Runtime configuration. Everything provider/model/flag related is externalized to env vars.

Secrets (LLM key, auth secret) are never included in `public()` output or logs.
"""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass, fields, replace

_DEFAULT_SECRET = "dev-only-secret-change-me"


def _coerce(value: str, default):
    if isinstance(default, bool):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(value)
    return value


@dataclass(frozen=True)
class Settings:
    env: str = "dev"
    domain: str = "enterprisex"
    db_path: str = ":memory:"
    # --- model provider (OpenAI-compatible or deterministic mock) ---
    llm_provider: str = "mock"  # mock | openai_compat
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "mock-extractive-1"
    llm_api_key: str = ""  # server-side only
    fallback_provider: str = "mock"
    # --- embeddings / vector store ---
    embed_provider: str = "hash"
    embed_dim: int = 256
    embed_version: str = "hash-256-v1"
    vector_store: str = "sqlite"  # sqlite (runtime) | pgvector (see migrations/pg)
    # --- feature flags ---
    ai_enabled: bool = True
    agent_enabled: bool = True
    agent_mode: str = "multi"  # multi (supervisor + specialists) | single (one planner, one tool)
    self_approval: bool = False
    # --- limits ---
    max_question_chars: int = 600
    max_prompt_chars: int = 12000
    max_output_tokens: int = 400
    llm_timeout_s: float = 20.0
    llm_retries: int = 2
    llm_backoff_base_s: float = 0.25
    llm_backoff_cap_s: float = 2.0
    max_concurrency: int = 8
    rate_limit_per_min: int = 60
    tenant_daily_token_budget: int = 200_000
    agent_max_steps: int = 8
    agent_max_tool_calls: int = 2
    agent_max_tasks: int = 4
    retrieval_k: int = 4
    retrieval_min_score: float = 0.08
    # --- cost / latency budgets (alerts) ---
    cost_per_1k_tokens: float = 0.0
    latency_budget_ms: float = 3000.0
    error_rate_budget: float = 0.05
    daily_cost_budget_usd: float = 5.0
    # --- security ---
    auth_secret: str = _DEFAULT_SECRET
    token_ttl_s: int = 3600
    allowed_link_hosts: str = ""  # comma-separated allowlist for rendered links
    prompt_env: str = "dev"
    prompts_dir: str = "prompts"
    domains_dir: str = "domains"

    @classmethod
    def from_env(cls, **overrides) -> "Settings":
        base = cls()
        values = {}
        for f in fields(cls):
            raw = os.environ.get("APP_" + f.name.upper())
            if raw is not None and raw != "":
                values[f.name] = _coerce(raw, getattr(base, f.name))
        values.update(overrides)
        s = replace(base, **values)
        s.validate()
        return s

    def validate(self) -> None:
        if self.agent_mode not in ("multi", "single"):
            raise RuntimeError("APP_AGENT_MODE must be multi or single")
        if self.env == "prod" and self.auth_secret == _DEFAULT_SECRET:
            raise RuntimeError("APP_AUTH_SECRET must be set in prod")
        if self.env == "prod" and self.llm_provider == "mock":
            raise RuntimeError("mock provider is not allowed in prod")

    def public(self) -> dict:
        d = asdict(self)
        d.pop("llm_api_key", None)
        d.pop("auth_secret", None)
        d["llm_api_key_configured"] = bool(self.llm_api_key)
        return d

    @property
    def link_allowlist(self) -> tuple[str, ...]:
        return tuple(h.strip().lower() for h in self.allowed_link_hosts.split(",") if h.strip())
