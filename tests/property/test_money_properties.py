"""Property tests for recon.money.

The oracle below uses ``fractions.Fraction``, which is exact. It lives in the
test suite only: it is an independent statement of what each rounding mode
means, so ``apply_bps`` is checked against a definition rather than against
itself.
"""

import math
from collections.abc import Callable
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from recon.money import RoundMode, apply_bps, format_amount, parse_amount

BPS_DENOMINATOR = 10_000
ALL_MODES = list(RoundMode)
HALF_MODES = [RoundMode.HALF_UP, RoundMode.HALF_EVEN]
SCALES = [1, 10, 100, 1000]

# Up to 10^15 minor units: far beyond any real transaction, still exact as int.
amounts = st.integers(min_value=-(10**15), max_value=10**15)
rates = st.integers(min_value=0, max_value=20_000)  # 0% to 200%
modes = st.sampled_from(ALL_MODES)
scales = st.sampled_from(SCALES)


def oracle(amount_minor: int, bps: int, mode: RoundMode) -> int:
    exact = Fraction(amount_minor * bps, BPS_DENOMINATOR)
    lower = math.floor(exact)
    frac = exact - lower
    if mode is RoundMode.FLOOR:
        return lower
    if mode is RoundMode.CEIL:
        return math.ceil(exact)
    if frac != Fraction(1, 2):
        return lower + (1 if frac > Fraction(1, 2) else 0)
    if mode is RoundMode.HALF_UP:  # ties away from zero
        return lower + 1 if exact > 0 else lower
    return lower if lower % 2 == 0 else lower + 1  # HALF_EVEN


# --- agreement with the definition ---------------------------------------


@given(amounts, rates, modes)
def test_apply_bps_matches_exact_rational_oracle(amount: int, bps: int, mode: RoundMode) -> None:
    assert apply_bps(amount, bps, mode) == oracle(amount, bps, mode)


@given(amounts, rates, modes)
def test_apply_bps_returns_int(amount: int, bps: int, mode: RoundMode) -> None:
    assert type(apply_bps(amount, bps, mode)) is int


@given(amounts, rates, st.sampled_from(HALF_MODES))
def test_half_modes_are_symmetric_in_sign(amount: int, bps: int, mode: RoundMode) -> None:
    # A refund of X must carry exactly the negated fee of a capture of X.
    assert apply_bps(-amount, bps, mode) == -apply_bps(amount, bps, mode)


@given(amounts, rates)
def test_floor_and_ceil_bracket_the_exact_value(amount: int, bps: int) -> None:
    floor = apply_bps(amount, bps, RoundMode.FLOOR)
    ceil = apply_bps(amount, bps, RoundMode.CEIL)
    exact = amount * bps % BPS_DENOMINATOR == 0
    assert ceil - floor == (0 if exact else 1)
    for mode in HALF_MODES:
        assert floor <= apply_bps(amount, bps, mode) <= ceil


# --- monotonicity --------------------------------------------------------


@given(amounts, amounts, rates, modes)
def test_apply_bps_is_monotonic_in_amount(a: int, b: int, bps: int, mode: RoundMode) -> None:
    low, high = min(a, b), max(a, b)
    assert apply_bps(low, bps, mode) <= apply_bps(high, bps, mode)


# --- HALF_UP versus HALF_EVEN --------------------------------------------


@given(amounts, rates)
def test_half_up_and_half_even_differ_only_on_exact_ties(amount: int, bps: int) -> None:
    up = apply_bps(amount, bps, RoundMode.HALF_UP)
    even = apply_bps(amount, bps, RoundMode.HALF_EVEN)
    is_tie = abs(amount * bps) % BPS_DENOMINATOR == BPS_DENOMINATOR // 2
    if not is_tie:
        assert up == even
    else:
        assert abs(up - even) <= 1


@given(st.integers(min_value=-(10**12), max_value=10**12).map(lambda k: 2 * k + 1))
def test_on_a_tie_they_differ_exactly_when_the_truncated_part_is_even(odd: int) -> None:
    # 50% of an odd amount is always k + 0.5 in magnitude, with k = |odd| // 2.
    up = apply_bps(odd, 5_000, RoundMode.HALF_UP)
    even = apply_bps(odd, 5_000, RoundMode.HALF_EVEN)
    k = abs(odd) // 2
    sign = 1 if odd > 0 else -1
    assert up == sign * (k + 1)
    assert even == sign * (k if k % 2 == 0 else k + 1)
    assert (up != even) == (k % 2 == 0)


# --- per-item rounding versus whole rounding (the ROUNDING break signature)


@given(st.lists(amounts, max_size=500), rates, modes)
def test_per_item_rounding_drifts_at_most_one_unit_per_item(
    items: list[int], bps: int, mode: RoundMode
) -> None:
    per_item = sum(apply_bps(a, bps, mode) for a in items)
    whole = apply_bps(sum(items), bps, mode)
    assert abs(per_item - whole) <= len(items)


@given(amounts, rates, modes)
def test_a_single_item_has_no_drift(amount: int, bps: int, mode: RoundMode) -> None:
    assert sum(apply_bps(a, bps, mode) for a in [amount]) == apply_bps(amount, bps, mode)


def test_design_doc_rounding_example_drifts_72_paise() -> None:
    # 400 rows of 349.50 at 2% fee then 18% GST on the fee, as in DESIGN.md:
    # GST per row is 125.82 paise, rounded half-up to 126. Summing first gives
    # 400 * 125.82 = 50328 exactly, per-row gives 400 * 126 = 50400. The doc's
    # "4.00" is the one-paisa-per-row upper bound, not this example's drift.
    fee = apply_bps(34_950, 200, RoundMode.HALF_UP)
    per_row_gst = sum(apply_bps(fee, 1_800, RoundMode.HALF_UP) for _ in range(400))
    whole_gst = apply_bps(fee * 400, 1_800, RoundMode.HALF_UP)
    assert per_row_gst - whole_gst == 72


def test_the_drift_bound_is_nearly_tight() -> None:
    # CEIL of 1 bps on 1 paisa is 1 per row but 1 for the whole batch.
    items = [1] * 400
    per_item = sum(apply_bps(a, 1, RoundMode.CEIL) for a in items)
    whole = apply_bps(sum(items), 1, RoundMode.CEIL)
    assert per_item - whole == len(items) - 1


# --- parse / format ------------------------------------------------------


@given(st.integers(min_value=-(10**18), max_value=10**18), scales)
def test_parse_round_trips_through_format(amount: int, scale: int) -> None:
    assert parse_amount(format_amount(amount, scale), scale) == amount


@given(st.integers(min_value=-(10**18), max_value=10**18), scales)
def test_format_round_trips_through_parse(amount: int, scale: int) -> None:
    text = format_amount(amount, scale)
    assert format_amount(parse_amount(text, scale), scale) == text


@given(st.integers(min_value=-(10**18), max_value=10**18), scales)
def test_format_has_exactly_the_scale_decimals(amount: int, scale: int) -> None:
    text = format_amount(amount, scale)
    decimals = len(str(scale)) - 1
    if decimals == 0:
        assert "." not in text
    else:
        assert len(text.split(".")[1]) == decimals
    assert "," not in text


def group_western(digits: str) -> str:
    head_len = len(digits) % 3 or 3
    groups = [digits[:head_len]] + [digits[i : i + 3] for i in range(head_len, len(digits), 3)]
    return ",".join(groups)


def group_indian(digits: str) -> str:
    if len(digits) <= 3:
        return digits
    head, last3 = digits[:-3], digits[-3:]
    first_len = len(head) % 2 or 2
    groups = [head[:first_len]] + [head[i : i + 2] for i in range(first_len, len(head), 2)]
    return ",".join([*groups, last3])


@given(
    st.integers(min_value=0, max_value=10**15),
    st.sampled_from([group_western, group_indian]),
    st.sampled_from(["", "-", "+"]),
    scales,
    st.data(),
)
def test_provable_thousands_separators_are_accepted(
    whole: int, grouper: Callable[[str], str], sign: str, scale: int, data: st.DataObject
) -> None:
    decimals = len(str(scale)) - 1
    frac = data.draw(st.text("0123456789", min_size=0, max_size=decimals)) if decimals else ""
    plain = f"{sign}{whole}" + (f".{frac}" if frac else "")
    grouped = f"{sign}{grouper(str(whole))}" + (f".{frac}" if frac else "")
    assert parse_amount(grouped, scale) == parse_amount(plain, scale)


@given(
    st.integers(min_value=0, max_value=10**9),
    scales,
    st.integers(min_value=1, max_value=4),
    st.data(),
)
def test_more_decimal_places_than_scale_is_rejected(
    whole: int, scale: int, extra: int, data: st.DataObject
) -> None:
    decimals = len(str(scale)) - 1
    frac = data.draw(st.text("0123456789", min_size=decimals + extra, max_size=decimals + extra))
    with pytest.raises(ValueError, match=r"decimal"):
        parse_amount(f"{whole}.{frac}", scale)
