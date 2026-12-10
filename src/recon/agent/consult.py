"""Ask the model about one break: at most twice, then stop.

The first ask is the evidence. If its answer fails validation, the second ask
is the same evidence with the failure appended. If that fails too, the
consultation ends unanswered and the caller escalates the break to a human.
There is no third ask and no retry loop.

Each ask is looked up in the cache first, by ``recon.agent.cache.cache_key``,
and the provider is called only on a miss. A provider that cannot answer raises
``ProviderError`` out of here: that is not a strike, and nothing is decided.

This module decides nothing about the database. It returns a ``Consultation``,
which records every attempt, so the caller can log each one.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass

from recon.agent.cache import ORIGIN_PROVIDER, CachedResponse, ResponseCache, cache_key
from recon.agent.config import Policy
from recon.agent.contract import ModelResponse, response_schema
from recon.agent.payload import ModelInput
from recon.agent.prompts import PROMPT_VERSION, Prompt, build_prompt
from recon.agent.providers import Provider
from recon.agent.validate import Verdict, validate
from recon.audit.chain import digest

MAX_ASKS = 2  # the design's "two strikes, then escalate"


@dataclass(frozen=True)
class Attempt:
    number: int  # 1 for the first ask, 2 for the re-ask
    key: str
    response_sha256: str
    prompt_tokens: int | None
    completion_tokens: int | None
    cache_hit: bool
    verdict: Verdict


@dataclass(frozen=True)
class Consultation:
    model: str
    prompt_version: str
    attempts: tuple[Attempt, ...]

    @property
    def accepted(self) -> ModelResponse | None:
        """The validated response, or None if both asks failed."""
        return self.attempts[-1].verdict.response

    @property
    def final(self) -> Attempt:
        return self.attempts[-1]


def allowed_actions(policy: Policy) -> dict[str, list[str]]:
    return {
        cause.value: sorted(a.value for a in policy.allowed_actions[cause])
        for cause in sorted(policy.allowed_actions)
    }


def prompt_version(policy: Policy) -> str:
    """The template's version, and the policy the prompt quotes: both change what is asked."""
    return f"{PROMPT_VERSION}/policy+{digest(allowed_actions(policy))[:12]}"


def failure_text(verdict: Verdict) -> str:
    assert verdict.failure is not None  # noqa: S101 -- only called on a failed verdict
    return f"{verdict.failure.check.value} check: {verdict.failure.reason}"


def build(model_input: ModelInput, policy: Policy, failure: str | None) -> Prompt:
    return build_prompt(model_input, allowed=allowed_actions(policy), failure=failure)


def _ask(  # noqa: PLR0913 -- one ask, fully described
    model_input: ModelInput,
    provider: Provider,
    cache: ResponseCache,
    policy: Policy,
    *,
    version: str,
    failure: str | None,
) -> tuple[CachedResponse, bool]:
    key = cache_key(model_input, version, provider.model, failure)
    cached = cache.get(key)
    if cached is not None:
        return cached, True
    completion = provider.complete(build(model_input, policy, failure), response_schema())
    entry = CachedResponse(
        key=key,
        model=provider.model,
        prompt_version=version,
        text=completion.text,
        prompt_tokens=completion.prompt_tokens,
        completion_tokens=completion.completion_tokens,
        origin=ORIGIN_PROVIDER,
    )
    cache.put(entry)
    return entry, False


def consult(
    model_input: ModelInput, provider: Provider, cache: ResponseCache, policy: Policy
) -> Consultation:
    """Ask, validate, and re-ask once on failure. Raises ``ProviderError`` if nobody answered."""
    version = prompt_version(policy)
    attempts: list[Attempt] = []
    failure: str | None = None
    for number in range(1, MAX_ASKS + 1):
        entry, hit = _ask(model_input, provider, cache, policy, version=version, failure=failure)
        verdict = validate(entry.text, model_input, policy)
        attempts.append(
            Attempt(
                number=number,
                key=entry.key,
                response_sha256=hashlib.sha256(entry.text.encode("utf-8")).hexdigest(),
                prompt_tokens=entry.prompt_tokens,
                completion_tokens=entry.completion_tokens,
                cache_hit=hit,
                verdict=verdict,
            )
        )
        if verdict.ok:
            break
        failure = failure_text(verdict)
    return Consultation(provider.model, version, tuple(attempts))


def as_audit(attempt: Attempt) -> Mapping[str, object]:
    """What the audit log keeps about one ask: enough to say why a card said what it said."""
    failure = attempt.verdict.failure
    return {
        "attempt": attempt.number,
        "cache_key": attempt.key,
        "cache_hit": attempt.cache_hit,
        "response_sha256": attempt.response_sha256,
        "prompt_tokens": attempt.prompt_tokens,
        "completion_tokens": attempt.completion_tokens,
        "checks_passed": [c.value for c in attempt.verdict.passed],
        "failed_check": None if failure is None else failure.check.value,
        "failure": None if failure is None else failure.reason,
    }
