"""Bounded subset-sum: find the one subset that hits a target, or say why not.

The search is allowed to fail, and failing is often the right answer: several
subsets is ambiguity, too many candidates or too many states is a refusal.
"""

import itertools
import random
import time

import pytest

from recon.engine.stage_grouping import SearchLimits, SearchOutcome, find_subset

# Found by brute force: exactly one subset of these sums to 756, exactly two to 693.
UNIQUE = [170, 184, 365, 189, 314, 264, 306, 243, 45, 57, 148, 252]
UNIQUE_TARGET = 756
TWICE = [272, 224, 94, 397, 185, 87, 260, 225, 30, 352, 49, 295]
TWICE_TARGET = 693
# Multiples of 1,000 minor units: no two sums are within a 500 tolerance unless equal.
SCALE = 1_000
TOLERANCE = 500
LIMITS = SearchLimits(max_states=50_000, max_steps=1_000_000)


def brute_force(amounts: list[int], target: int, tolerance: int) -> list[tuple[int, ...]]:
    """Every non-empty subset within tolerance of the target: the oracle, for small inputs."""
    return [
        combo
        for size in range(1, len(amounts) + 1)
        for combo in itertools.combinations(range(len(amounts)), size)
        if abs(sum(amounts[i] for i in combo) - target) <= tolerance
    ]


def scaled(values: list[int]) -> list[int]:
    return [v * SCALE for v in values]


def test_the_oracle_agrees_with_the_fixtures() -> None:
    assert len(brute_force(scaled(UNIQUE), UNIQUE_TARGET * SCALE, TOLERANCE)) == 1
    assert len(brute_force(scaled(TWICE), TWICE_TARGET * SCALE, TOLERANCE)) == 2


def test_a_unique_subset_is_found() -> None:
    amounts = scaled(UNIQUE)
    result = find_subset(
        amounts, UNIQUE_TARGET * SCALE, TOLERANCE, max_candidates=2_000, limits=LIMITS
    )
    assert result.outcome is SearchOutcome.FOUND
    (expected,) = brute_force(amounts, UNIQUE_TARGET * SCALE, TOLERANCE)
    assert result.chosen == expected
    assert result.candidate_count == len(amounts)


def test_two_subsets_are_ambiguous_and_neither_is_returned() -> None:
    result = find_subset(
        scaled(TWICE), TWICE_TARGET * SCALE, TOLERANCE, max_candidates=2_000, limits=LIMITS
    )
    assert result.outcome is SearchOutcome.AMBIGUOUS
    assert result.chosen == ()


def test_two_identical_amounts_are_two_subsets() -> None:
    result = find_subset([5_000, 5_000, 9_000], 5_000, 0, max_candidates=10, limits=LIMITS)
    assert result.outcome is SearchOutcome.AMBIGUOUS


def test_no_subset_is_reported_as_such() -> None:
    result = find_subset([3_000, 5_000], 4_000, 0, max_candidates=10, limits=LIMITS)
    assert result.outcome is SearchOutcome.NO_SUBSET


def test_negative_amounts_take_part() -> None:
    # A refund inside a reconstructed payout: 10,000 + 5,000 - 3,000.
    result = find_subset([10_000, -3_000, 5_000, 7_777], 12_000, 0, max_candidates=10,
                         limits=LIMITS)  # fmt: skip
    assert result.outcome is SearchOutcome.FOUND
    assert result.chosen == (0, 1, 2)


def test_a_target_within_tolerance_of_nothing_is_refused() -> None:
    # The empty subset would match: there is nothing to reconstruct.
    result = find_subset([1_000, 2_000], 300, 500, max_candidates=10, limits=LIMITS)
    assert result.outcome is SearchOutcome.NO_SUBSET
    assert result.chosen == ()


def test_more_candidates_than_the_cap_is_refused_without_searching() -> None:
    amounts = [1_000] * 5_000
    started = time.perf_counter()
    result = find_subset(amounts, 3_000, 0, max_candidates=2_000, limits=LIMITS)
    assert time.perf_counter() - started < 1
    assert result.outcome is SearchOutcome.TOO_MANY_CANDIDATES
    assert result.candidate_count == 5_000


def test_an_exploding_state_space_stops_at_the_cap() -> None:
    # 1,500 distinct paise amounts: the reachable sums pass any sane cap quickly.
    rng = random.Random(5)  # noqa: S311 -- a reproducible draw
    amounts = [rng.randint(10_000, 5_000_000) for _ in range(1_500)]
    target = sum(amounts) // 2
    started = time.perf_counter()
    result = find_subset(amounts, target, TOLERANCE, max_candidates=2_000, limits=LIMITS)
    assert time.perf_counter() - started < 1
    assert result.outcome is SearchOutcome.SEARCH_CAPPED


def test_the_step_budget_bounds_work_even_when_states_stay_small() -> None:
    # Every amount is 1,000, so there are few distinct sums but many steps.
    amounts = [1_000] * 1_900
    limits = SearchLimits(max_states=50_000, max_steps=10_000)
    result = find_subset(amounts, 950_000, 0, max_candidates=2_000, limits=limits)
    assert result.outcome is SearchOutcome.SEARCH_CAPPED


@pytest.mark.parametrize("seed", range(5))
def test_the_search_agrees_with_brute_force_on_small_random_sets(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 -- a reproducible draw
    amounts = [rng.choice([-1, 1]) * rng.randint(1, 40) * SCALE for _ in range(11)]
    target = rng.randint(1, 120) * SCALE
    oracle = brute_force(amounts, target, TOLERANCE)
    result = find_subset(amounts, target, TOLERANCE, max_candidates=100, limits=LIMITS)
    if not oracle:
        assert result.outcome is SearchOutcome.NO_SUBSET
    elif len(oracle) == 1:
        assert result.outcome is SearchOutcome.FOUND
        assert result.chosen == oracle[0]
    else:
        assert result.outcome is SearchOutcome.AMBIGUOUS
