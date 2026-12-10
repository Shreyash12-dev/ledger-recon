"""Chat completions in the OpenAI wire format: Groq, OpenRouter and Cerebras all speak it.

JSON mode is asked for, and the schema travels in the system prompt as well,
because not every hosted model enforces a schema. The validator is what
enforces it either way.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from recon.agent.config import ProviderConfig
from recon.agent.prompts import Prompt
from recon.agent.providers.base import Completion, ProviderError, count, post_json


class OpenAICompatibleProvider:
    def __init__(self, config: ProviderConfig, api_key: str, client: httpx.Client) -> None:
        self._config = config
        self._key = api_key
        self._client = client

    @property
    def model(self) -> str:
        return self._config.model

    def complete(self, prompt: Prompt, schema: Mapping[str, Any]) -> Completion:
        body = {
            "model": self._config.model,
            "temperature": self._config.temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": prompt.system},
                {"role": "user", "content": prompt.user},
            ],
        }
        url = self._config.base_url.rstrip("/") + "/chat/completions"
        reply = post_json(self._client, url, body, {"Authorization": f"Bearer {self._key}"})
        try:
            text = reply["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"{url} answered without a message") from exc
        usage = reply.get("usage") or {}
        return Completion(
            text=text if isinstance(text, str) else "",
            prompt_tokens=count(usage.get("prompt_tokens")),
            completion_tokens=count(usage.get("completion_tokens")),
        )
