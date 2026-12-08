"""All arithmetic on amounts.

An amount is a signed ``int`` in minor units; its currency travels separately as
a string. This module uses integer arithmetic only: no ``float``, no ``Decimal``,
no true division. Every other module that needs to compute with an amount calls
in here.

``scale`` everywhere means the number of minor units per major unit, the same
value as ``rule_set.minor_unit_scale`` in config (100 for INR, 1000 for KWD,
1 for JPY). It must be a positive power of ten.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import assert_never

# One basis point is one ten-thousandth. A unit definition, not a rate.
_BPS_PER_UNIT = 10_000


class RoundMode(StrEnum):
    """How an inexact result is rounded to a whole minor unit.

    HALF_UP   ties go away from zero, so the mode is symmetric for refunds
    HALF_EVEN ties go to the even neighbour
    FLOOR     towards negative infinity
    CEIL      towards positive infinity
    """

    HALF_UP = "half_up"
    HALF_EVEN = "half_even"
    FLOOR = "floor"
    CEIL = "ceil"


class AmountError(ValueError):
    """Raised for an amount or scale this module refuses to interpret."""


def apply_bps(amount_minor: int, bps: int, mode: RoundMode) -> int:
    """Return ``amount_minor * bps / 10_000`` rounded to a whole minor unit by ``mode``.

    ``bps`` must be non-negative. Raises ``AmountError`` otherwise.
    """
    if bps < 0:
        raise AmountError(f"bps must be non-negative, got {bps}")
    return _divide(amount_minor * bps, _BPS_PER_UNIT, RoundMode(mode))


def _divide(numerator: int, denominator: int, mode: RoundMode) -> int:
    """Divide ``numerator`` by a positive ``denominator``, rounding by ``mode``.

    Integer floor division and remainder only. ``divmod`` floors towards negative
    infinity, so ``remainder`` is always in ``[0, denominator)``.
    """
    quotient, remainder = divmod(numerator, denominator)
    if mode is RoundMode.FLOOR:
        return quotient
    if mode is RoundMode.CEIL:
        return quotient + (1 if remainder else 0)
    twice = 2 * remainder
    if twice < denominator:
        return quotient
    if twice > denominator:
        return quotient + 1
    # Exact tie: the true value is quotient + 1/2.
    if mode is RoundMode.HALF_UP:
        # Away from zero: up for positives; for negatives the floor already is.
        return quotient + 1 if numerator > 0 else quotient
    if mode is RoundMode.HALF_EVEN:
        return quotient if quotient % 2 == 0 else quotient + 1
    assert_never(mode)


def parse_amount(text: str, scale: int) -> int:
    """Parse a decimal amount string into signed minor units.

    Accepts an optional leading sign, ASCII digits, an optional ``.`` followed by
    at most as many digits as ``scale`` allows, and comma thousands separators
    only where their grouping is provably Western (3-3-3) or Indian (2-2-3).
    Surrounding whitespace is ignored. Anything else raises ``AmountError``.
    """
    decimals = _decimal_places(scale)
    match = _AMOUNT_SHAPE.fullmatch(text.strip())
    if match is None:
        raise AmountError(f"not a decimal amount: {text!r}")
    sign, whole, fraction = match.group("sign", "whole", "fraction")
    fraction = fraction or ""

    if "," in fraction:
        raise AmountError(f"separator in the fractional part of {text!r}")
    if "," in whole:
        if not _grouping_is_provable(whole.split(",")):
            raise AmountError(f"thousands separators in {text!r} follow no known grouping")
        whole = whole.replace(",", "")
    if len(fraction) > decimals:
        raise AmountError(
            f"{text!r} has {len(fraction)} decimal places; scale {scale} allows {decimals}"
        )

    # Only ASCII digits reach int(): the pattern admits nothing else.
    value = int(whole) * scale
    if decimals:
        value += int(fraction.ljust(decimals, "0"))
    return -value if sign == "-" else value


# Sign, an integer part of ASCII digits and commas, then optionally "." and at
# least one more digit or comma. Commas are checked separately so a bad one gets
# a precise message rather than a generic shape error.
_AMOUNT_SHAPE = re.compile(r"(?P<sign>[+-]?)(?P<whole>[0-9,]+)(?:\.(?P<fraction>[0-9,]+))?")

_GROUP = 3  # every grouping style ends in a group of three
_INDIAN_GROUP = 2  # Indian lakh/crore grouping: 2-digit groups before the last three


def _grouping_is_provable(groups: list[str]) -> bool:
    """True when comma-separated digit groups are Western (1,234,567) or Indian (12,34,567)."""
    head, *tail = groups
    if not head or head.startswith("0") or any(not g for g in tail):
        return False
    western = 1 <= len(head) <= _GROUP and all(len(g) == _GROUP for g in tail)
    indian = (
        1 <= len(head) <= _INDIAN_GROUP
        and len(tail[-1]) == _GROUP
        and all(len(g) == _INDIAN_GROUP for g in tail[:-1])
    )
    return western or indian


def format_amount(amount_minor: int, scale: int) -> str:
    """Format minor units as a plain decimal string: no separators, ``-`` for negatives."""
    decimals = _decimal_places(scale)
    sign = "-" if amount_minor < 0 else ""
    whole, fraction = divmod(abs(amount_minor), scale)
    if decimals == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{fraction:0{decimals}d}"


def _decimal_places(scale: int) -> int:
    """Return log10(scale), refusing anything that is not a positive power of ten."""
    if type(scale) is not int or scale < 1:
        raise AmountError(f"scale must be a positive power of ten, got {scale!r}")
    places = 0
    rest = scale
    while rest % 10 == 0:
        rest //= 10
        places += 1
    if rest != 1:
        raise AmountError(f"scale must be a positive power of ten, got {scale!r}")
    return places


def as_outflow(amount_minor: int) -> int:
    """Sign an amount as money leaving the company, whichever sign the source used.

    The result is never positive: ``as_outflow(500) == as_outflow(-500) == -500``.
    """
    return -abs(amount_minor)


def from_debit_credit(debit_minor: int | None, credit_minor: int | None) -> int:
    """Combine a statement's separate withdrawal and deposit columns into one signed amount.

    A credit (money in) is positive, a debit (money out) negative. ``None`` is an
    empty column; a zero beside a non-zero value counts as empty. Raises
    ``AmountError`` when both columns are empty, both are non-zero, or either is
    negative: each of those is a row this module cannot sign without guessing.
    """
    if debit_minor is None and credit_minor is None:
        raise AmountError("neither a debit nor a credit amount")
    debit = 0 if debit_minor is None else debit_minor
    credit = 0 if credit_minor is None else credit_minor
    if debit < 0 or credit < 0:
        raise AmountError(f"negative debit or credit column: debit {debit}, credit {credit}")
    if debit and credit:
        raise AmountError(f"both debit {debit} and credit {credit} are filled")
    return credit - debit  # at most one of the two is non-zero


def apply_bps_to_unit(amount_minor: int, bps: int, mode: RoundMode, unit_minor: int) -> int:
    """``apply_bps``, rounded once to a whole multiple of ``unit_minor``.

    With ``unit_minor == 1`` this is ``apply_bps``. ``unit_minor`` must be at
    least 1 and ``bps`` non-negative. Raises ``AmountError`` otherwise.
    """
    if bps < 0:
        raise AmountError(f"bps must be non-negative, got {bps}")
    if unit_minor < 1:
        raise AmountError(f"unit_minor must be at least 1, got {unit_minor}")
    # One division by (bps denominator * unit), so there is a single rounding.
    steps = _divide(amount_minor * bps, _BPS_PER_UNIT * unit_minor, RoundMode(mode))
    return steps * unit_minor


def total(*amounts_minor: int) -> int:
    """The sum of the amounts; 0 for none."""
    return sum(amounts_minor)


def net_of(gross_minor: int, *deductions_minor: int) -> int:
    """``gross_minor`` less every deduction. A negative deduction adds back."""
    return gross_minor - total(*deductions_minor)
