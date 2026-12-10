"""The agent's two config files: which provider and model (agent.yaml), and which
actions each cause permits (policy.yaml).

Nothing has a default. A provider's model name, base URL and temperature are
stated in the file or the file is refused, so a model cannot change underneath
a cache because a library's default moved.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

from recon.agent.contract import ProposedAction
from recon.rules.schema import Cause

Name = Annotated[StrictStr, Field(min_length=1)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ProviderKind(StrEnum):
    OPENAI_COMPATIBLE = "openai_compatible"  # Groq, OpenRouter, Cerebras: one wire format
    OLLAMA = "ollama"


class ProviderConfig(_Strict):
    kind: ProviderKind
    base_url: Name
    model: Name
    temperature: Annotated[StrictInt, Field(ge=0)]
    timeout_seconds: Annotated[StrictInt, Field(ge=1)]
    api_key_env: Name | None = None

    @model_validator(mode="after")
    def _hosted_needs_a_key(self) -> Self:
        if self.kind is ProviderKind.OPENAI_COMPATIBLE and self.api_key_env is None:
            raise ValueError("a hosted provider names the environment variable holding its key")
        return self


class AgentConfig(_Strict):
    provider: Name
    cache_dir: Name
    providers: Mapping[str, ProviderConfig]

    @model_validator(mode="after")
    def _provider_is_configured(self) -> Self:
        if self.provider not in self.providers:
            raise ValueError(
                f"provider {self.provider!r} is not configured; have {sorted(self.providers)}"
            )
        return self

    @property
    def selected(self) -> ProviderConfig:
        return self.providers[self.provider]


class Policy(_Strict):
    allowed_actions: Mapping[Cause, frozenset[ProposedAction]]

    @model_validator(mode="after")
    def _every_cause_is_listed(self) -> Self:
        missing = sorted(c.value for c in Cause if c not in self.allowed_actions)
        if missing:
            raise ValueError(f"policy names no actions for {', '.join(missing)}")
        return self

    def permits(self, cause: Cause, action: ProposedAction) -> bool:
        return action in self.allowed_actions[cause]


def _read(path: Path) -> object:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_agent_config(path: Path) -> AgentConfig:
    return AgentConfig.model_validate(_read(path), strict=False)


def load_policy(path: Path) -> Policy:
    return Policy.model_validate(_read(path), strict=False)
