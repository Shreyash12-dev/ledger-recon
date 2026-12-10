"""Providers: chosen by config, model pinned in config, and no socket opened in a test.

HTTP goes through ``httpx.MockTransport``, which answers in-process.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from agent_factories import CONFIG, POLICY, ambiguous_break

from recon.agent.config import AgentConfig, ProviderConfig, load_agent_config, load_policy
from recon.agent.consult import build
from recon.agent.contract import response_schema
from recon.agent.providers import Offline, ProviderError, make_provider
from recon.agent.providers.ollama import OllamaProvider
from recon.agent.providers.openai_compatible import OpenAICompatibleProvider

AGENT = load_agent_config(CONFIG / "agent.yaml")
SRC = Path(__file__).resolve().parents[2] / "src" / "recon"


def client(answer: dict[str, object], seen: list[httpx.Request], status: int = 200) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=answer)

    return httpx.Client(transport=httpx.MockTransport(handle))


def test_the_provider_is_chosen_by_config() -> None:
    assert AGENT.provider in AGENT.providers
    assert {p.kind.value for p in AGENT.providers.values()} == {"openai_compatible", "ollama"}


def test_no_model_name_is_written_in_the_source() -> None:
    names = {p.model for p in AGENT.providers.values()}
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert not [n for n in names if n in text], path


def test_without_a_key_the_hosted_provider_is_offline_and_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosted = AGENT.providers["groq"]
    assert hosted.api_key_env is not None
    monkeypatch.setenv(hosted.api_key_env, "")
    provider = make_provider(hosted)
    assert isinstance(provider, Offline)
    assert provider.model == hosted.model
    with pytest.raises(ProviderError, match=hosted.api_key_env):
        provider.complete(build(ambiguous_break(), POLICY, None), response_schema())


def test_the_hosted_provider_sends_the_pinned_model_at_temperature_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosted = AGENT.providers["groq"]
    assert hosted.api_key_env is not None
    monkeypatch.setenv(hosted.api_key_env, "test-key-not-real")
    seen: list[httpx.Request] = []
    answer = {
        "choices": [{"message": {"content": '{"cause": "FEE"}'}}],
        "usage": {"prompt_tokens": 900, "completion_tokens": 80},
    }
    provider = make_provider(hosted, client(answer, seen))
    assert isinstance(provider, OpenAICompatibleProvider)
    done = provider.complete(build(ambiguous_break(), POLICY, None), response_schema())
    assert done.text == '{"cause": "FEE"}'
    assert (done.prompt_tokens, done.completion_tokens) == (900, 80)
    (request,) = seen
    body = json.loads(request.content)
    assert request.url == hosted.base_url + "/chat/completions"
    assert request.headers["authorization"] == "Bearer test-key-not-real"
    assert body["model"] == hosted.model
    assert body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"}


def test_ollama_sends_the_schema_as_its_format() -> None:
    local = AGENT.providers["ollama"]
    seen: list[httpx.Request] = []
    answer = {"message": {"content": "{}"}, "prompt_eval_count": 700, "eval_count": 60}
    provider = make_provider(local, client(answer, seen))
    assert isinstance(provider, OllamaProvider)
    done = provider.complete(build(ambiguous_break(), POLICY, None), response_schema())
    assert (done.prompt_tokens, done.completion_tokens) == (700, 60)
    body = json.loads(seen[0].content)
    assert body["model"] == local.model
    assert body["format"] == response_schema()
    assert body["options"] == {"temperature": 0}
    assert body["stream"] is False


@pytest.mark.parametrize("status", [429, 500, 401])
def test_an_error_status_is_a_provider_error_not_an_answer(status: int) -> None:
    provider = make_provider(AGENT.providers["ollama"], client({"error": "no"}, [], status))
    with pytest.raises(ProviderError, match=str(status)):
        provider.complete(build(ambiguous_break(), POLICY, None), response_schema())


def test_a_dead_network_is_a_provider_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    dead = httpx.Client(transport=httpx.MockTransport(refuse))
    provider = make_provider(AGENT.providers["ollama"], dead)
    with pytest.raises(ProviderError, match="refused"):
        provider.complete(build(ambiguous_break(), POLICY, None), response_schema())


# --- config ----------------------------------------------------------------------------------


def test_an_unconfigured_provider_is_refused() -> None:
    with pytest.raises(ValueError, match="not configured"):
        AgentConfig.model_validate(
            {"provider": "nope", "cache_dir": "x", "providers": {}}, strict=False
        )


def test_a_hosted_provider_must_name_its_key_variable() -> None:
    with pytest.raises(ValueError, match="environment variable"):
        ProviderConfig.model_validate(
            {
                "kind": "openai_compatible",
                "base_url": "https://example.invalid",
                "model": "m",
                "temperature": 0,
                "timeout_seconds": 5,
            },
            strict=False,
        )


def test_a_policy_that_leaves_out_a_cause_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text("allowed_actions:\n  FEE: [investigate]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="CHARGEBACK"):
        load_policy(path)


def test_a_policy_naming_an_unknown_action_is_refused(tmp_path: Path) -> None:
    body = (CONFIG / "policy.yaml").read_text(encoding="utf-8")
    path = tmp_path / "policy.yaml"
    path.write_text(body.replace("[investigate]", "[approve]"), encoding="utf-8")
    with pytest.raises(ValueError, match="approve"):
        load_policy(path)
