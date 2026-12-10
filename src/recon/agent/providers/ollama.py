"""A local model through Ollama's chat API: the offline fallback, and no key at all.

Ollama takes the JSON schema itself as ``format`` and constrains decoding to it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from recon.agent.config import ProviderConfig
from recon.agent.prompts import Prompt
from recon.agent.providers.base import Completion, ProviderError, count, post_json


class OllamaProvider:
    def __init__(self, config: ProviderConfig, client: httpx.Client) -> None:
        self._config = config
        self._client = client

    @property
    def model(self) -> str:
        return self._config.model

    def complete(self, prompt: Prompt, schema: Mapping[str, Any]) -> Completion:
        body = {
            "model": self._config.model,
            "stream": False,
            "format": dict(schema),
            "options": {"temperature": self._config.temperature},
            "messages": [
                {"role": "system", "content": prompt.system},
                {"role": "user", "content": prompt.user},
            ],
        }
        url = self._config.base_url.rstrip("/") + "/api/chat"
        reply = post_json(self._client, url, body, {})
        message = reply.get("message")
        if not isinstance(message, dict):
            raise ProviderError(f"{url} answered without a message")
        text = message.get("content")
        return Completion(
            text=text if isinstance(text, str) else "",
            prompt_tokens=count(reply.get("prompt_eval_count")),
            completion_tokens=count(reply.get("eval_count")),
        )
