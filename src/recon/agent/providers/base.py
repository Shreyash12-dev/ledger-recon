"""What every provider shares: the protocol, its result, and its one error."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from recon.agent.prompts import Prompt


@dataclass(frozen=True)
class Completion:
    text: str
    prompt_tokens: int | None
    completion_tokens: int | None


class ProviderError(RuntimeError):
    """The provider gave no answer. Not a validation failure."""


class Provider(Protocol):
    @property
    def model(self) -> str: ...

    def complete(self, prompt: Prompt, schema: Mapping[str, Any]) -> Completion: ...


def post_json(
    client: httpx.Client, url: str, body: Mapping[str, Any], headers: Mapping[str, str]
) -> dict[str, Any]:
    """POST ``body`` and return the JSON reply, turning every transport failure into one error."""
    try:
        reply = client.post(url, json=dict(body), headers=dict(headers))
    except httpx.HTTPError as exc:
        raise ProviderError(f"{url}: {exc}") from exc
    if reply.status_code != httpx.codes.OK:
        raise ProviderError(f"{url} answered {reply.status_code}: {reply.text[:300]}")
    try:
        parsed = reply.json()
    except ValueError as exc:
        raise ProviderError(f"{url} answered with something that is not JSON") from exc
    if not isinstance(parsed, dict):
        raise ProviderError(f"{url} answered with a JSON {type(parsed).__name__}")
    return parsed


def count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
