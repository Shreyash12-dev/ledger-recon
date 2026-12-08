"""Sign convention (FR-9): money into the company is positive, money out negative."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from recon.money import AmountError, as_outflow, from_debit_credit

amounts = st.integers(min_value=-(10**15), max_value=10**15)
magnitudes = st.integers(min_value=1, max_value=10**15)

# --- as_outflow --------------------------------------------------------------


@pytest.mark.parametrize(("source", "expected"), [(500, -500), (-500, -500), (0, 0), (1, -1)])
def test_as_outflow_examples(source: int, expected: int) -> None:
    assert as_outflow(source) == expected


@given(amounts)
def test_as_outflow_is_never_positive_and_keeps_the_magnitude(amount: int) -> None:
    result = as_outflow(amount)
    assert result <= 0
    assert abs(result) == abs(amount)


@given(amounts)
def test_as_outflow_is_idempotent(amount: int) -> None:
    # A source that already signs its refunds negative must not be flipped back.
    assert as_outflow(as_outflow(amount)) == as_outflow(amount)


# --- from_debit_credit -------------------------------------------------------


@pytest.mark.parametrize(
    ("debit", "credit", "expected"),
    [
        (None, 97_640, 97_640),  # a deposit
        (1_770, None, -1_770),  # a withdrawal
        (0, 97_640, 97_640),  # "0.00" in the unused column
        (1_770, 0, -1_770),
        (0, 0, 0),
        (None, 0, 0),
        (0, None, 0),
    ],
)
def test_from_debit_credit_examples(debit: int | None, credit: int | None, expected: int) -> None:
    assert from_debit_credit(debit, credit) == expected


@pytest.mark.parametrize(
    ("debit", "credit"),
    [
        (None, None),  # no amount at all
        (100, 200),  # both sides filled
        (-100, None),  # a negative withdrawal could be a reversal or a typo
        (None, -100),
        (-100, 0),
        (0, -100),
    ],
)
def test_from_debit_credit_refuses_to_guess(debit: int | None, credit: int | None) -> None:
    with pytest.raises(AmountError):
        from_debit_credit(debit, credit)


@given(magnitudes)
def test_debit_and_credit_of_one_amount_cancel(amount: int) -> None:
    assert from_debit_credit(amount, None) + from_debit_credit(None, amount) == 0
    assert from_debit_credit(None, amount) == amount
