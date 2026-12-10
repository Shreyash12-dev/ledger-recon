"""Providers for tests: scripted answers, and a record of every prompt they were sent."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from recon.agent.prompts import Prompt
from recon.agent.providers import Completion, ProviderError


class ScriptedProvider:
    """Answers with ``replies`` in order. A call past the end is a test failure, loudly."""

    def __init__(self, replies: list[str], model: str = "stub-model") -> None:
        self._replies = list(replies)
        self._model = model
        self.prompts: list[Prompt] = []

    @property
    def model(self) -> str:
        return self._model

    def complete(self, prompt: Prompt, schema: Mapping[str, Any]) -> Completion:
        self.prompts.append(prompt)
        if not self._replies:
            raise AssertionError(f"asked a {len(self.prompts)}th time; the script has ended")
        return Completion(self._replies.pop(0), prompt_tokens=1200, completion_tokens=150)


class Unreachable:
    """A provider with no network and no key: every call fails, and is counted."""

    def __init__(self, model: str) -> None:
        self._model = model
        self.calls = 0

    @property
    def model(self) -> str:
        return self._model

    def complete(self, prompt: Prompt, schema: Mapping[str, Any]) -> Completion:
        self.calls += 1
        raise ProviderError("no network in tests")
