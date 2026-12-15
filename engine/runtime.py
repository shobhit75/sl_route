"""Dependency container: wires every service from Settings. Tests/CI inject mocks via overrides."""
from __future__ import annotations

from dataclasses import dataclass

from .agent import AgentRunner
from .ask import AskService
from .config import Settings
from .domain import DomainPack, load_domain
from .embeddings import Embedder, get_embedder
from .llm import LLMService, Provider
from .multiagent import MultiAgentRunner
from .obs import Metrics
from .prompts import PromptRegistry
from .rag import RagIndex
from .safety import RateLimiter
from .store import Store
from .tools import ToolGateway


@dataclass
class Runtime:
    settings: Settings
    store: Store
    embedder: Embedder
    rag: RagIndex
    metrics: Metrics
    llm: LLMService
    prompts: PromptRegistry
    pack: DomainPack
    tools: ToolGateway
    ask: AskService
    agent: AgentRunner
    limiter: RateLimiter


def build_runtime(settings: Settings | None = None, *, primary: Provider | None = None, fallback: Provider | None = None,
                  store: Store | None = None, sleep=None, load_data: bool = False) -> Runtime:
    s = settings or Settings.from_env()
    store = store or Store(s.db_path)
    embedder = get_embedder(s)
    pack = load_domain(s.domain, s.domains_dir)
    if pack.setup:
        pack.setup(store)
    metrics = Metrics()
    kwargs = {"sleep": sleep} if sleep else {}
    llm = LLMService(s, store, metrics, primary, fallback, **kwargs)
    rag = RagIndex(store, embedder)
    prompts = PromptRegistry(s.prompts_dir, s.prompt_env)
    tools = ToolGateway(pack, store, s.self_approval)
    ask = AskService(s, store, rag, llm, prompts, pack, metrics)
    runner = MultiAgentRunner if s.agent_mode == "multi" else AgentRunner
    agent = runner(s, store, ask, llm, prompts, pack, tools)
    rt = Runtime(s, store, embedder, rag, metrics, llm, prompts, pack, tools, ask, agent, RateLimiter(s.rate_limit_per_min))
    if load_data:
        from .synth import load_dataset  # local import: only needed for demos/tests

        load_dataset(rt)
    return rt
