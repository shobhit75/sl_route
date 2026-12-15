import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.auth import Principal  # noqa: E402
from engine.config import Settings  # noqa: E402
from engine.domain import list_domains  # noqa: E402
from engine.runtime import build_runtime  # noqa: E402
from engine.synth import load_dataset  # noqa: E402

import os

DOMAINS = [d for d in list_domains(ROOT / "domains") if os.environ.get("TEST_DOMAIN", d) == d]  # CI matrix: one domain per job


def pytest_generate_tests(metafunc):
    if "domain" in metafunc.fixturenames:
        metafunc.parametrize("domain", DOMAINS)


def make_rt(domain, **over):
    s = Settings.from_env(domain=domain, prompt_env="ci", llm_provider="mock", db_path=":memory:",
                          prompts_dir=str(ROOT / "prompts"), domains_dir=str(ROOT / "domains"), **over)
    rt = build_runtime(s, sleep=lambda *_: asyncio.sleep(0))
    load_dataset(rt)
    return rt


@pytest.fixture
def rt(domain):
    return make_rt(domain)


def principal(rt, role, tenant="acme", user=None):
    return Principal(tenant, user or f"u-{role}", role, frozenset(rt.pack.role_scopes[role]))


def role_with(rt, scope, *, without=None):
    for r in rt.pack.spec.roles:
        if scope in r.scopes and (without is None or without not in r.scopes):
            return r.name
    raise LookupError(scope)


def run(coro):
    return asyncio.run(coro)
