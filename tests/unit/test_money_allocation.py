"""Allocation arithmetic in money.py: how much of one amount can go towards another."""

import pytest

from recon.money import AmountError, allowance, fits_within, take_toward


@pytest.mark.parametrize(
    ("remaining", "available", "expected"),
    [
        (100, 30, 30),  # all of a smaller slot
        (30, 100, 30),  # never past what remains
        (-100, -30, -30),  # refunds are negative and fill negative gaps
        (-30, -100, -30),
        (100, -30, 0),  # opposite signs never offset each other
        (-100, 30, 0),
        (0, 50, 0),
        (50, 0, 0),
    ],
)
def test_take_toward(remaining: int, available: int, expected: int) -> None:
    assert take_toward(remaining, available) == expected


@pytest.mark.parametrize(
    ("per_unit", "units", "cap", "expected"),
    [(2, 400, 500, 500), (2, 10, 500, 20), (2, 0, 500, 0), (0, 400, 500, 0)],
)
def test_allowance_scales_per_unit_up_to_the_cap(
    per_unit: int, units: int, cap: int, expected: int
) -> None:
    assert allowance(per_unit, units, cap) == expected


@pytest.mark.parametrize(("per_unit", "units", "cap"), [(-1, 1, 1), (1, -1, 1), (1, 1, -1)])
def test_allowance_refuses_negative_inputs(per_unit: int, units: int, cap: int) -> None:
    with pytest.raises(AmountError):
        allowance(per_unit, units, cap)


@pytest.mark.parametrize(
    ("allocated", "amount", "expected"),
    [
        (100, 100, True),
        (0, 100, True),
        (101, 100, False),  # more than the record holds
        (-1, 100, False),  # a credit cannot be allocated as a debit
        (-100, -100, True),
        (-101, -100, False),
        (1, -100, False),
        (0, 0, True),
        (1, 0, False),
    ],
)
def test_fits_within(allocated: int, amount: int, expected: bool) -> None:
    assert fits_within(allocated, amount) is expected
