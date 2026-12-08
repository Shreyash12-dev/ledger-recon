"""Stage 2: amount and date within tolerance, for records the exact stage left.

The amount band is the larger of the absolute floor and the basis-point band.
More than one surviving candidate is ambiguity, and ambiguity is never matched.
"""

import random

from engine_factories import (
    CREDIT_DAY,
    RULES,
    at_day,
    bank,
    gateway,
    ledger,
    payout,
    with_tolerances,
)

from recon.engine.legs import LEDGER_GATEWAY, PAYOUT_BANK
from recon.engine.model import EvidenceKind, Group, RecordType, Role, Stage
from recon.engine.records import GatewayRecord, LedgerRecord
from recon.engine.stage_tolerance import match_tolerance

# Floor 1.00 and 5 bps, as written here so the arithmetic below can be checked
# by hand. The tests pin the config to these values rather than trusting it.
RULES_HERE = with_tolerances(RULES, floor_minor=100, bps=5, days=2)


def matched(
    left: list[LedgerRecord], right: list[GatewayRecord], linked: frozenset[str] = frozenset()
) -> tuple[Group, ...]:
    return match_tolerance(LEDGER_GATEWAY, left, right, RULES_HERE, linked).groups


def test_a_single_candidate_within_band_and_window_matches() -> None:
    (group,) = matched([ledger("le_1", 1_000_000)], [gateway("pay_1", 1_000_050)])
    assert group.stage is Stage.TOLERANCE
    assert group.residual_minor == -50  # ledger less gross
    assert group.status == "partial"
    principals = {
        (m.natural_key, m.allocated_minor) for m in group.members if m.role is Role.PRINCIPAL
    }
    assert principals == {("ledger:internal:le_1", 1_000_000), ("gw:razorpay:pay_1", 1_000_050)}
    roles = sorted(m.role for m in group.members if m.record_type is RecordType.GATEWAY_TXN)
    assert roles == sorted([Role.PRINCIPAL, Role.FEE, Role.TAX])


def test_an_exact_amount_on_the_same_day_has_no_residual() -> None:
    (group,) = matched([ledger("le_1", 1_000_000)], [gateway("pay_1", 1_000_000)])
    assert group.residual_minor == 0
    assert group.status == "matched"


def test_small_amounts_use_the_absolute_floor() -> None:
    # 5 bps of 100.00 is 0.05, so the 1.00 floor applies.
    assert matched([ledger("le_1", 10_000)], [gateway("pay_1", 10_100)])
    assert not matched([ledger("le_1", 10_000)], [gateway("pay_1", 10_101)])


def test_large_amounts_use_the_basis_point_band() -> None:
    # 5 bps of 5,00,000.00 is 250.00, so the floor is irrelevant.
    assert matched([ledger("le_1", 50_000_000)], [gateway("pay_1", 50_025_000)])
    assert not matched([ledger("le_1", 50_000_000)], [gateway("pay_1", 50_025_001)])
    assert matched([ledger("le_1", 50_000_000)], [gateway("pay_1", 49_975_000)])
    assert not matched([ledger("le_1", 50_000_000)], [gateway("pay_1", 49_974_999)])


def test_the_date_window_comes_from_the_rule_file() -> None:
    assert matched([ledger("le_1", 10_000)], [gateway("pay_1", 10_000, at=at_day(2))])
    assert not matched([ledger("le_1", 10_000)], [gateway("pay_1", 10_000, at=at_day(3))])
    wider = with_tolerances(RULES_HERE, days=3)
    result = match_tolerance(
        LEDGER_GATEWAY, [ledger("le_1", 10_000)], [gateway("pay_1", 10_000, at=at_day(3))], wider
    )
    assert result.groups


# --- refusing to guess --------------------------------------------------------------


def test_two_identical_amounts_on_the_same_date_produce_no_match() -> None:
    left = [ledger("le_1", 1_000_000)]
    right = [gateway("pay_1", 1_000_000), gateway("pay_2", 1_000_000)]
    result = match_tolerance(LEDGER_GATEWAY, left, right, RULES_HERE)
    assert result.groups == ()
    (evidence,) = result.evidence
    assert evidence.kind is EvidenceKind.AMBIGUOUS_CANDIDATES
    assert evidence.stage is Stage.TOLERANCE
    assert evidence.subjects == ("ledger:internal:le_1",)
    assert evidence.candidates == ("gw:razorpay:pay_1", "gw:razorpay:pay_2")
    # Left for the grouping stage, not dropped.
    assert len(result.left_rest) == 1
    assert len(result.right_rest) == 2


def test_two_ledger_rows_competing_for_one_gateway_line_produce_no_match() -> None:
    left = [ledger("le_1", 1_000_000), ledger("le_2", 1_000_000)]
    result = match_tolerance(LEDGER_GATEWAY, left, [gateway("pay_1", 1_000_000)], RULES_HERE)
    assert result.groups == ()
    (evidence,) = result.evidence
    assert evidence.subjects == ("gw:razorpay:pay_1",)
    assert evidence.candidates == ("ledger:internal:le_1", "ledger:internal:le_2")


def test_two_pairs_of_identical_amounts_produce_no_match() -> None:
    left = [ledger("le_1", 1_000_000), ledger("le_2", 1_000_000)]
    right = [gateway("pay_1", 1_000_000), gateway("pay_2", 1_000_000)]
    assert matched(left, right) == ()


def test_a_closer_candidate_is_not_preferred_over_a_further_one() -> None:
    # Both are inside the band. Picking the nearer one is still a guess.
    right = [gateway("pay_1", 1_000_000), gateway("pay_2", 1_000_010)]
    assert matched([ledger("le_1", 1_000_000)], right) == ()


def test_ambiguity_elsewhere_does_not_block_an_unambiguous_pair() -> None:
    left = [ledger("le_1", 1_000_000), ledger("le_2", 2_000_000)]
    right = [gateway("pay_1", 1_000_000), gateway("pay_2", 1_000_000), gateway("pay_3", 2_000_000)]
    (group,) = matched(left, right)
    assert {m.natural_key for m in group.members} == {"ledger:internal:le_2", "gw:razorpay:pay_3"}


# --- what the stage may consider ------------------------------------------------------


def test_records_linked_by_identifier_are_not_considered() -> None:
    # The exact stage found these by id and refused them: that is a break, not a
    # pair to rescue on amount alone.
    left, right = [ledger("le_1", 1_000_000)], [gateway("pay_1", 1_000_000)]
    result = match_tolerance(
        LEDGER_GATEWAY, left, right, RULES_HERE, frozenset({"ledger:internal:le_1"})
    )
    assert result.groups == ()
    assert result.left_rest == tuple(left)


def test_currencies_must_agree() -> None:
    assert not matched([ledger("le_1", 10_000, currency="USD")], [gateway("pay_1", 10_000)])


def test_event_types_must_agree() -> None:
    assert not matched([ledger("le_1", 10_000, event="adjustment")], [gateway("pay_1", 10_000)])


def test_cross_currency_records_are_not_tolerance_matched() -> None:
    # No amount is comparable without a conversion; that is not this stage's job.
    left = [ledger("le_1", 39_370, currency="USD", rate=884_000, instrument="card",
                   scope="international")]  # fmt: skip
    right = [gateway("pay_1", 3_480_308, currency="USD", settle_currency="INR", rate=884_000,
                     instrument="card", scope="international")]  # fmt: skip
    assert not matched(left, right)


# --- payout to bank -----------------------------------------------------------------


def test_a_payout_and_an_unreferenced_bank_credit_within_band_match() -> None:
    p = payout("utr_1", 486_782_272)
    line = bank("s_1", 486_782_272 - 10_000, value_date=CREDIT_DAY)
    (group,) = match_tolerance(PAYOUT_BANK, [p], [line], RULES_HERE).groups
    assert group.residual_minor == 10_000
    assert group.stage is Stage.TOLERANCE


def test_two_identical_bank_credits_for_one_payout_produce_no_match() -> None:
    lines = [bank("s_1", 5_000_000), bank("s_2", 5_000_000)]
    result = match_tolerance(PAYOUT_BANK, [payout("utr_1", 5_000_000)], lines, RULES_HERE)
    assert result.groups == ()
    assert [e.kind for e in result.evidence] == [EvidenceKind.AMBIGUOUS_CANDIDATES]


# --- determinism ----------------------------------------------------------------------


def test_input_order_does_not_change_the_result() -> None:
    left = [ledger(f"le_{n:03d}", 10_000 + 1_000 * (n % 40)) for n in range(60)]
    right = [gateway(f"pay_{n:03d}", 10_000 + 1_000 * (n % 50)) for n in range(80)]
    first = match_tolerance(LEDGER_GATEWAY, left, right, RULES_HERE)
    assert first.groups  # some amounts are unique on both sides
    assert first.evidence  # and some are not
    rng = random.Random(5)  # noqa: S311 -- a reproducible shuffle
    for _ in range(5):
        rng.shuffle(left)
        rng.shuffle(right)
        assert match_tolerance(LEDGER_GATEWAY, left, right, RULES_HERE) == first
