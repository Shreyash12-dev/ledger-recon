"""Rounding to a unit, and the sums the fee decomposition needs."""

import math
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from recon.money import AmountError, RoundMode, apply_bps, apply_bps_to_unit, net_of, total

amounts = st.integers(min_value=-(10**15), max_value=10**15)
rates = st.integers(min_value=0, max_value=20_000)
modes = st.sampled_from(list(RoundMode))
units = st.sampled_from([1, 5, 10, 25, 100, 1000])


def oracle(amount: int, bps: int, mode: RoundMode, unit: int) -> int:
    """The definition, in exact rationals: round once, to a multiple of ``unit``."""
    exact = Fraction(amount * bps, 10_000 * unit)
    lower = math.floor(exact)
    half = exact - lower == Fraction(1, 2)
    if mode is RoundMode.FLOOR:
        steps = lower
    elif mode is RoundMode.CEIL:
        steps = math.ceil(exact)
    elif not half:
        steps = lower + (1 if exact - lower > Fraction(1, 2) else 0)
    elif mode is RoundMode.HALF_UP:  # ties away from zero
        steps = lower + 1 if exact > 0 else lower
    else:
        steps = lower if lower % 2 == 0 else lower + 1
    return steps * unit


@given(amounts, rates, modes, units)
def test_matches_the_definition(amount: int, bps: int, mode: RoundMode, unit: int) -> None:
    result = apply_bps_to_unit(amount, bps, mode, unit)
    assert result == oracle(amount, bps, mode, unit)
    assert type(result) is int
    assert result % unit == 0


@given(amounts, rates, modes)
def test_a_unit_of_one_is_apply_bps(amount: int, bps: int, mode: RoundMode) -> None:
    assert apply_bps_to_unit(amount, bps, mode, 1) == apply_bps(amount, bps, mode)


@given(amounts, amounts, rates, modes, units)
def test_monotonic_in_amount(a: int, b: int, bps: int, mode: RoundMode, unit: int) -> None:
    low, high = sorted((a, b))
    assert apply_bps_to_unit(low, bps, mode, unit) <= apply_bps_to_unit(high, bps, mode, unit)


@pytest.mark.parametrize(
    ("amount", "mode", "expected"),
    [
        (34_950, RoundMode.HALF_UP, 700),  # 2% is 699, to the nearest 100
        (34_950, RoundMode.FLOOR, 600),
        (34_950, RoundMode.CEIL, 700),
        (2_500, RoundMode.HALF_UP, 100),  # 2% is 50: a tie
        (2_500, RoundMode.HALF_EVEN, 0),
        (7_500, RoundMode.HALF_EVEN, 200),
        (-2_500, RoundMode.HALF_UP, -100),
    ],
)
def test_unit_examples(amount: int, mode: RoundMode, expected: int) -> None:
    assert apply_bps_to_unit(amount, 200, mode, 100) == expected


def test_it_rounds_once_not_twice() -> None:
    # 2% of 2,475 is 49.5, whose nearest 100 is 0. Rounding to a whole minor unit
    # first would make it 50, and 50 would then round up to 100.
    assert apply_bps_to_unit(2_475, 200, RoundMode.HALF_UP, 100) == 0


@pytest.mark.parametrize(("bps", "unit"), [(200, 0), (200, -100), (-1, 100)])
def test_bad_rate_or_unit_is_refused(bps: int, unit: int) -> None:
    with pytest.raises(AmountError):
        apply_bps_to_unit(1_000, bps, RoundMode.HALF_UP, unit)


@given(st.lists(amounts, max_size=50))
def test_total(items: list[int]) -> None:
    assert total(*items) == sum(items)
    assert type(total(*items)) is int


@given(amounts, st.lists(amounts, max_size=10))
def test_net_of(gross: int, deductions: list[int]) -> None:
    assert net_of(gross, *deductions) + sum(deductions) == gross
    assert net_of(gross) == gross


def test_net_of_design_example() -> None:
    assert net_of(100_000, 2_000, 360) == 97_640
