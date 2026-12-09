"""Break identity: a fingerprint over the cause and the subjects, and deliberately not the amount.

If the amount were in it, every new piece of evidence that moved the amount would
open a second break for the same underlying problem.
"""

import inspect

import pytest

from recon.breaks.fingerprint import break_fingerprint

KEYS = ["ledger:internal:le_1", "gw:razorpay:pay_1"]


def test_it_is_a_sha256_hex_digest() -> None:
    digest = break_fingerprint("FEE", KEYS)
    assert len(digest) == 64
    assert int(digest, 16) >= 0


def test_the_order_the_subjects_arrive_in_does_not_matter() -> None:
    assert break_fingerprint("FEE", KEYS) == break_fingerprint("FEE", list(reversed(KEYS)))


def test_a_different_cause_is_a_different_break() -> None:
    assert break_fingerprint("FEE", KEYS) != break_fingerprint("FEE_TAX", KEYS)


@pytest.mark.parametrize(
    "other",
    [KEYS[:1], [*KEYS, "gw:razorpay:pay_2"], ["ledger:internal:le_1", "gw:razorpay:pay_9"]],
)
def test_different_subjects_are_a_different_break(other: list[str]) -> None:
    assert break_fingerprint("FEE", KEYS) != break_fingerprint("FEE", other)


def test_the_amount_is_not_an_input() -> None:
    assert list(inspect.signature(break_fingerprint).parameters) == ["cause", "subjects"]


def test_subjects_cannot_run_together_into_another_break() -> None:
    # Joined without a separator these would read the same.
    assert break_fingerprint("FEE", ["ab", "c"]) != break_fingerprint("FEE", ["a", "bc"])


def test_the_value_is_pinned() -> None:
    # A stored fingerprint must survive a library upgrade, so its serialisation is fixed:
    # sha256 of the compact JSON of ["break", cause, sorted subject keys].
    assert break_fingerprint("FEE", KEYS) == (
        "c7b0a1a5e51f8044add2d5c7ee2255301f7be373f09213588cba77d05e887da2"
    )
