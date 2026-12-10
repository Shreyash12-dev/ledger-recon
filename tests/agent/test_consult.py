"""Two strikes, then escalate: one re-ask with the failure appended, and never a third."""

from __future__ import annotations

from pathlib import Path

import pytest
from agent_factories import GW_A, LEDGER_A, POLICY, ambiguous_break, response
from stubs import ScriptedProvider, Unreachable

from recon.agent.cache import ResponseCache, cache_key
from recon.agent.consult import MAX_ASKS, consult, prompt_version
from recon.agent.providers import ProviderError
from recon.agent.validate import Check

INVENTED_NUMBER = response(explanation="The bank shows 1,200.00 against 1,134.37.")
INVENTED_REF = response(evidence_refs=["gw:razorpay:pay_nonexistent"])


@pytest.fixture
def cache(tmp_path: Path) -> ResponseCache:
    return ResponseCache(tmp_path / "cache")


def test_a_valid_first_answer_is_accepted_with_one_ask(cache: ResponseCache) -> None:
    provider = ScriptedProvider([response()])
    found = consult(ambiguous_break(), provider, cache, POLICY)
    assert found.accepted is not None
    assert len(found.attempts) == 1
    assert len(provider.prompts) == 1


def test_a_failure_is_re_asked_once_with_the_failure_appended(cache: ResponseCache) -> None:
    provider = ScriptedProvider([INVENTED_NUMBER, response()])
    found = consult(ambiguous_break(), provider, cache, POLICY)
    assert found.accepted is not None
    assert [a.verdict.ok for a in found.attempts] == [False, True]
    first, second = provider.prompts
    assert "rejected by the validator" not in first.user
    assert second.user.startswith(first.user)
    appended = second.user.removeprefix(first.user)
    assert "numbers check" in appended
    assert "1200" in appended
    assert second.system == first.system


def test_a_second_failure_ends_it_with_no_third_ask(cache: ResponseCache) -> None:
    provider = ScriptedProvider([INVENTED_NUMBER, INVENTED_REF, response()])
    found = consult(ambiguous_break(), provider, cache, POLICY)
    assert found.accepted is None
    assert len(found.attempts) == MAX_ASKS == 2
    assert len(provider.prompts) == 2
    failure = found.final.verdict.failure
    assert failure is not None
    assert failure.check is Check.REFS


def test_an_answer_is_cached_under_the_designed_key(cache: ResponseCache) -> None:
    shown = ambiguous_break()
    consult(shown, ScriptedProvider([response()]), cache, POLICY)
    key = cache_key(shown, prompt_version(POLICY), "stub-model")
    stored = cache.get(key)
    assert stored is not None
    assert stored.text == response()
    assert stored.model == "stub-model"


def test_the_same_evidence_twice_asks_once(cache: ResponseCache) -> None:
    provider = ScriptedProvider([INVENTED_NUMBER, response()])
    first = consult(ambiguous_break(), provider, cache, POLICY)
    again = consult(ambiguous_break(), Unreachable("stub-model"), cache, POLICY)
    assert [a.cache_hit for a in first.attempts] == [False, False]
    assert [a.cache_hit for a in again.attempts] == [True, True]
    assert [a.response_sha256 for a in again.attempts] == [
        a.response_sha256 for a in first.attempts
    ]
    assert again.accepted == first.accepted


def test_another_model_or_other_evidence_is_another_key() -> None:
    shown, version = ambiguous_break(), prompt_version(POLICY)
    key = cache_key(shown, version, "model-a")
    assert key == cache_key(ambiguous_break(), version, "model-a")
    assert key != cache_key(shown, version, "model-b")
    assert key != cache_key(shown, version + "x", "model-a")
    assert key != cache_key(ambiguous_break(narration="x"), version, "model-a")
    assert key != cache_key(shown, version, "model-a", failure="numbers check: ...")


def test_a_provider_that_cannot_answer_is_not_a_strike(cache: ResponseCache) -> None:
    provider = Unreachable("stub-model")
    with pytest.raises(ProviderError):
        consult(ambiguous_break(), provider, cache, POLICY)
    assert provider.calls == 1  # not retried


def test_a_read_only_cache_is_never_written(tmp_path: Path) -> None:
    cache = ResponseCache(tmp_path / "fixtures", read_only=True)
    consult(ambiguous_break(), ScriptedProvider([response()]), cache, POLICY)
    assert not (tmp_path / "fixtures").exists()


def test_the_numbers_and_refs_an_accepted_answer_cites_came_from_the_input(
    cache: ResponseCache,
) -> None:
    found = consult(ambiguous_break(), ScriptedProvider([response()]), cache, POLICY)
    assert found.accepted is not None
    assert {LEDGER_A, GW_A} <= set(found.accepted.evidence_refs)
