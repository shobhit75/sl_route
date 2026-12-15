"""Domain pack loader. A pack = domain.yaml (schema, roles, tools, synthetic spec) + logic.py
(AI logic function + tool implementations) + data/ (versioned synthetic dataset). Nothing else varies."""
from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

STANDARD_SCOPES = {"records:read", "ask", "tools:read", "tools:write", "tools:approve", "docs:write", "audit:read", "ops:read"}


class RoleSpec(BaseModel):
    name: str
    description: str = ""
    scopes: list[str]

    @model_validator(mode="after")
    def _scopes_known(self):
        bad = set(self.scopes) - STANDARD_SCOPES
        if bad:
            raise ValueError(f"role {self.name}: unknown scopes {sorted(bad)}")
        return self


class ToolDecl(BaseModel):
    name: str
    description: str
    kind: Literal["read", "write"]
    scope: str
    input_schema: dict
    output_schema: dict
    timeout_s: float = 3.0
    requires_approval: bool = False
    example: str = ""
    triggers: list[str] = Field(default_factory=list)
    arg_patterns: dict[str, str] = Field(default_factory=dict)
    allowed_roles: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _write_needs_approval(self):
        if self.kind == "write" and not self.requires_approval:
            raise ValueError(f"write tool {self.name} must set requires_approval: true")
        return self


class KindSpec(BaseModel):
    kind: str
    metric: str
    unit: str
    range: tuple[int, int]
    title: str
    text: str
    roles: list[str]


class SynthSpec(BaseModel):
    seed: int = 7
    tenants: list[str] = ["acme", "globex"]
    subjects: list[str]
    kinds: list[KindSpec]


class DomainSpec(BaseModel):
    name: str
    title: str
    description: str
    guidance: str = ""
    roles: list[RoleSpec]
    entities: dict[str, dict[str, str]]
    tools: list[ToolDecl]
    synth: SynthSpec
    capstone: str = ""

    @model_validator(mode="after")
    def _checks(self):
        names = {r.name for r in self.roles}
        if len(names) < 5:
            raise ValueError("a domain needs at least 5 job roles")
        for k in self.synth.kinds:
            if set(k.roles) - names:
                raise ValueError(f"kind {k.kind} references unknown roles")
        for t in self.tools:
            if t.scope not in STANDARD_SCOPES:
                raise ValueError(f"tool {t.name}: unknown scope")
            if set(t.allowed_roles) - names:
                raise ValueError(f"tool {t.name}: unknown allowed roles {sorted(set(t.allowed_roles) - names)}")
        for need in ("audit:read", "tools:approve", "ops:read"):
            if not any(need in r.scopes for r in self.roles):
                raise ValueError(f"no role holds required scope {need}")
        if len({t.name for t in self.tools}) != len(self.tools):
            raise ValueError("duplicate tool names")
        if sum(1 for t in self.tools if t.kind == "read") < 1 or sum(1 for t in self.tools if t.kind == "write") < 1:
            raise ValueError("a domain needs at least one read and one write tool")
        return self


@dataclass
class DomainPack:
    spec: DomainSpec
    path: Path
    ai_logic: Callable[[str, list[dict]], dict]
    tool_impls: dict[str, Callable[[Any, dict], dict]]
    compensators: dict[str, Callable[[Any, dict, dict], dict]]
    setup: Callable[[Any], None] | None

    @property
    def role_scopes(self) -> dict[str, list[str]]:
        return {r.name: r.scopes for r in self.spec.roles}

    @property
    def data_dir(self) -> Path:
        return self.path / "data"


def list_domains(root: str | Path = "domains") -> list[str]:
    return sorted(p.name for p in Path(root).iterdir() if (p / "domain.yaml").exists())


def load_domain(name: str, root: str | Path = "domains") -> DomainPack:
    path = Path(root) / name
    spec = DomainSpec.model_validate(yaml.safe_load((path / "domain.yaml").read_text()))
    mod_spec = importlib.util.spec_from_file_location(f"domain_{name}_logic", path / "logic.py")
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    impls = dict(getattr(mod, "TOOLS", {}))
    missing = {t.name for t in spec.tools} - set(impls)
    if missing:
        raise ValueError(f"{name}: logic.py missing tool implementations {sorted(missing)}")
    return DomainPack(spec, path, mod.ai_logic, impls, dict(getattr(mod, "COMPENSATORS", {})), getattr(mod, "setup", None))
