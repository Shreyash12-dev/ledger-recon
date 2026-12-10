"""Provider adapters: one protocol, ``complete(prompt, schema)``, and one class per wire format.

Which provider runs, and which model it runs, is config (config/agent.yaml).
Nothing here names a model. A provider that cannot answer (no key, no network,
a rate limit, a server error) raises ``ProviderError``. That is not a strike
against the break: the model never answered, so there is nothing to validate,
and the break waits for the next attempt untouched.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

import httpx
from dotenv import load_dotenv

from recon.agent.config import ProviderConfig, ProviderKind
from recon.agent.prompts import Prompt
from recon.agent.providers.base import Completion, Provider, ProviderError
from recon.agent.providers.ollama import OllamaProvider
from recon.agent.providers.openai_compatible import OpenAICompatibleProvider

__all__ = ["Completion", "Offline", "Provider", "ProviderError", "make_provider"]


class Offline:
    """A provider that is never reachable: for a run that must use the cache or nothing."""

    def __init__(self, model: str, reason: str) -> None:
        self._model = model
        self.reason = reason

    @property
    def model(self) -> str:
        return self._model

    def complete(self, prompt: Prompt, schema: Mapping[str, Any]) -> Completion:
        raise ProviderError(self.reason)


def make_provider(config: ProviderConfig, client: httpx.Client | None = None) -> Provider:
    """The provider ``config`` describes. A hosted one with no key in the environment is Offline.

    ``client`` is for tests, which hand in a transport that never opens a socket.
    """
    http = client or httpx.Client(timeout=config.timeout_seconds)
    if config.kind is ProviderKind.OLLAMA:
        return OllamaProvider(config, http)
    load_dotenv()
    variable = config.api_key_env or ""
    key = os.environ.get(variable, "")
    if not key:
        return Offline(config.model, f"{variable} is not set, so {config.base_url} is not called")
    return OpenAICompatibleProvider(config, key, http)
