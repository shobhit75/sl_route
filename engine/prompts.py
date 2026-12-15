"""Versioned prompt registry. Prompts are reviewed files (owner, version, rationale) in git.

Resolution order for the active version of prompt <id>:
  1. env var APP_PROMPT_PIN_<ID> (emergency rollback without a deploy)
  2. prompts/registry.yaml -> environments.<env>.<id>
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

_VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")


@dataclass(frozen=True)
class Prompt:
    id: str
    version: str
    owner: str
    rationale: str
    system: str
    user: str

    def render(self, **variables) -> tuple[str, str]:
        def sub(tpl: str) -> str:
            return _VAR.sub(lambda m: str(variables[m.group(1)]), tpl)
        return sub(self.system), sub(self.user)


class PromptRegistry:
    def __init__(self, root: str | Path = "prompts", env: str = "dev"):
        self.root, self.env = Path(root), env
        self._registry = yaml.safe_load((self.root / "registry.yaml").read_text())

    def active_version(self, prompt_id: str) -> str:
        pin = os.environ.get(f"APP_PROMPT_PIN_{prompt_id.upper()}")
        if pin:
            return pin
        return self._registry["environments"][self.env][prompt_id]

    def get(self, prompt_id: str, version: str | None = None) -> Prompt:
        version = version or self.active_version(prompt_id)
        path = self.root / f"{prompt_id}.{version}.yaml"
        if not path.exists():
            raise KeyError(f"prompt {prompt_id}@{version} not found")
        d = yaml.safe_load(path.read_text())
        for req in ("owner", "version", "rationale", "system", "user"):
            if req not in d:
                raise ValueError(f"{path.name} missing required field {req!r}")
        return Prompt(prompt_id, str(d["version"]), d["owner"], d["rationale"], d["system"], d["user"])

    def versions(self, prompt_id: str) -> list[str]:
        return sorted(p.name.split(".")[1] for p in self.root.glob(f"{prompt_id}.*.yaml"))

    def approved_previous(self, prompt_id: str) -> str | None:
        return self._registry.get("rollback", {}).get(prompt_id)
