"""The money helpers the matching cascade uses: bands, comparison, buckets, conversion."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from recon.money import (
    AmountError,
    RoundMode,
    apply_bps,
    bucket,
    convert_bounds,
    format_percent,
    gap_outside,
    share_bps,
    tolerance_band,
    within,
)

amounts = st.integers(min_value=-(10**12), max_value=10**12)


# --- tolerance_band: the larger of an absolute floor and a basis-point band ----


def test_band_is_the_floor_when_the_proportional_part_is_smaller() -> None:
    # 5 bps of 1,000.00 is 0.50, under a 1.00 floor.
    assert tolerance_band(100_000, floor_minor=100, bps=5) == 100


def test_band_is_proportional_when_that_is_larger() -> None:
    # 5 bps of 5,00,000.00 is 250.00, far over a 1.00 floor.
    assert tolerance_band(50_000_000, floor_minor=100, bps=5) == 25_000


def test_band_rounds_the_proportional_part_down() -> None:
    # 5 bps of 3,49,999.99 is 174.999995: never widened by rounding.
    assert tolerance_band(34_999_999, floor_minor=0, bps=5) == 17_499


def test_band_is_symmetric_in_sign() -> None:
    assert tolerance_band(-50_000_000, 100, 5) == tolerance_band(50_000_000, 100, 5)


def test_band_refuses_negative_parameters() -> None:
    with pytest.raises(AmountError):
        tolerance_band(1_000, floor_minor=-1, bps=5)
    with pytest.raises(AmountError):
        tolerance_band(1_000, floor_minor=100, bps=-5)


@given(amounts, st.integers(0, 10**6), st.integers(0, 10_000))
def test_band_is_never_below_either_part(amount: int, floor: int, bps: int) -> None:
    band = tolerance_band(amount, floor, bps)
    assert band >= floor
    assert band >= apply_bps(abs(amount), bps, RoundMode.FLOOR)
    assert band in (floor, apply_bps(abs(amount), bps, RoundMode.FLOOR))


@given(st.integers(0, 10**12), st.integers(0, 10**12), st.integers(0, 10**4), st.integers(0, 10**4))
def test_band_is_monotonic_in_the_amount(a: int, b: int, floor: int, bps: int) -> None:
    low, high = sorted((a, b))
    assert tolerance_band(low, floor, bps) <= tolerance_band(high, floor, bps)


# --- within -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b", "tolerance", "expected"),
    [
        (1_000, 1_000, 0, True),
        (1_000, 1_001, 0, False),
        (1_000, 1_100, 100, True),
        (1_000, 1_101, 100, False),
        (1_000, 900, 100, True),
        (-500, 500, 1_000, True),
        (-500, 501, 1_000, False),
    ],
)
def test_within(a: int, b: int, tolerance: int, expected: bool) -> None:
    assert within(a, b, tolerance) is expected


def test_within_refuses_a_negative_tolerance() -> None:
    with pytest.raises(AmountError):
        within(1, 1, -1)


@given(amounts, amounts, st.integers(0, 10**6))
def test_within_is_symmetric(a: int, b: int, tolerance: int) -> None:
    assert within(a, b, tolerance) is within(b, a, tolerance)


# --- bucket -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "width", "expected"),
    [(0, 100, 0), (99, 100, 0), (100, 100, 1), (199, 100, 1), (-1, 100, -1), (-100, 100, -1)],
)
def test_bucket(amount: int, width: int, expected: int) -> None:
    assert bucket(amount, width) == expected


def test_bucket_refuses_a_width_under_one() -> None:
    with pytest.raises(AmountError):
        bucket(5, 0)


@given(amounts, amounts, st.integers(1, 10**6))
def test_amounts_within_one_width_are_in_the_same_or_adjacent_bucket(
    a: int, b: int, width: int
) -> None:
    # The property candidate blocking relies on: a counterpart within one bucket
    # width is never more than one bucket away.
    if within(a, b, width):
        assert abs(bucket(a, width) - bucket(b, width)) <= 1


# --- convert_bounds and gap_outside: FX without choosing a rounding mode -----------


def test_convert_bounds_brackets_every_rounding_of_the_conversion() -> None:
    # USD 393.70 at 88.40 is 34,803.08 exactly: both bounds agree.
    assert convert_bounds(39_370, 884_000) == (3_480_308, 3_480_308)
    # USD 42.47 at 88.10 is 3,741.607: any rounding gives 3,741.60 or 3,741.61.
    assert convert_bounds(4_247, 881_000) == (374_160, 374_161)


def test_convert_bounds_refuses_a_negative_rate() -> None:
    with pytest.raises(AmountError):
        convert_bounds(100, -1)


@given(amounts, st.integers(0, 10**7))
def test_convert_bounds_contain_every_rounding_mode(amount: int, rate: int) -> None:
    low, high = convert_bounds(amount, rate)
    assert all(low <= apply_bps(amount, rate, mode) <= high for mode in RoundMode)
    assert high - low <= 1


@pytest.mark.parametrize(
    ("value", "low", "high", "expected"),
    [(5, 3, 7, 0), (3, 3, 7, 0), (7, 3, 7, 0), (9, 3, 7, 2), (1, 3, 7, -2)],
)
def test_gap_outside(value: int, low: int, high: int, expected: int) -> None:
    assert gap_outside(value, low, high) == expected


def test_gap_outside_refuses_an_inverted_range() -> None:
    with pytest.raises(AmountError):
        gap_outside(5, 7, 3)


# --- share_bps and format_percent: match rates -------------------------------------


@pytest.mark.parametrize(
    ("part", "whole", "expected"),
    [(0, 10, 0), (10, 10, 10_000), (1, 3, 3_333), (2, 3, 6_666), (4_990, 5_004, 9_972)],
)
def test_share_bps_rounds_down(part: int, whole: int, expected: int) -> None:
    # Rounding down: a match rate is never overstated.
    assert share_bps(part, whole) == expected


@pytest.mark.parametrize(("part", "whole"), [(1, 0), (0, 0), (-1, 10), (11, 10), (1, -5)])
def test_share_bps_refuses_a_part_outside_the_whole(part: int, whole: int) -> None:
    with pytest.raises(AmountError):
        share_bps(part, whole)


@given(st.integers(1, 10**15), st.data())
def test_share_bps_is_within_one_bps_below_the_true_share(whole: int, data: st.DataObject) -> None:
    part = data.draw(st.integers(0, whole))
    share = share_bps(part, whole)
    assert share * whole <= part * 10_000 < (share + 1) * whole


@pytest.mark.parametrize(
    ("bps", "expected"), [(0, "0.00%"), (9_972, "99.72%"), (10_000, "100.00%"), (5, "0.05%")]
)
def test_format_percent(bps: int, expected: str) -> None:
    assert format_percent(bps) == expected
