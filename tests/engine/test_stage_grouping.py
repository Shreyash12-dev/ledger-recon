"""Stage 3: N-to-M grouping of gateway transactions into payouts, in three paths.

1. Declared: transactions carry the payout's reference.
2. Reconstructed: no reference, so a bounded search for the one subset that fits.
3. Split: a refund deducted across payouts, allocated greedily by natural key.

Amounts here have no fee or tax, so a transaction's net is its gross and the
arithmetic can be checked by hand.
"""

from __future__ import annotations

import random
import time
from collections.abc import Sequence

from engine_factories import CREDIT_DAY, RULES, at_day, bank, gateway, payout, with_grouping

from recon.engine.allocation import check_allocations
from recon.engine.cascade import run_cascade
from recon.engine.model import (
    Confidence,
    Evidence,
    EvidenceKind,
    Group,
    Leg,
    RecordType,
    Role,
    Stage,
)
from recon.engine.records import GatewayRecord, PayoutRecord, Records
from recon.engine.stage_grouping import SearchLimits, match_grouping
from recon.money import total

# 2 per member, 5.00 in all, at most 2,000 candidates: pinned so the tests do not
# drift with the config.
RULES_HERE = with_grouping(RULES, per_member=2, total=500, max_members=2_000)
LIMITS = SearchLimits(max_states=50_000, max_steps=1_000_000)


def txn(payment: str, amount: int, *, ref: str | None = None, day: int = 0) -> GatewayRecord:
    event = "capture" if amount >= 0 else "refund"
    return gateway(payment, amount, fee=0, tax=0, payout_ref=ref, event=event, at=at_day(day))


def a_payout(utr: str, net: int, *, currency: str = "INR") -> PayoutRecord:
    return payout(utr, net, net=net, currency=currency)


def grouping(
    payouts: Sequence[PayoutRecord], txns: Sequence[GatewayRecord]
) -> tuple[tuple[Group, ...], tuple[Evidence, ...]]:
    result = match_grouping(payouts, txns, RULES_HERE, LIMITS)
    return result.groups, result.evidence


def allocations(group: Group, record_type: RecordType) -> dict[str, int]:
    return {m.natural_key: m.allocated_minor for m in group.members if m.record_type is record_type}


def kinds(evidence: Sequence[Evidence]) -> list[EvidenceKind]:
    return [e.kind for e in evidence]


# --- path 1: declared ---------------------------------------------------------------


def test_transactions_carrying_a_payout_reference_are_grouped_under_it() -> None:
    txns = [txn("pay_1", 100_000, ref="utr_1"), txn("pay_2", 250_000, ref="utr_1"),
            txn("pay_3", -40_000, ref="utr_1")]  # fmt: skip
    (group,), evidence = grouping([a_payout("utr_1", 310_000)], txns)
    assert evidence == ()
    assert group.leg is Leg.GATEWAY_PAYOUT
    assert group.stage is Stage.GROUPING
    assert group.confidence_permille == Confidence.DECLARED
    assert group.residual_minor == 0
    assert group.status == "matched"
    assert allocations(group, RecordType.PAYOUT) == {"payout:razorpay:utr_1": 310_000}
    assert allocations(group, RecordType.GATEWAY_TXN) == {
        "gw:razorpay:pay_1": 100_000,
        "gw:razorpay:pay_2": 250_000,
        "gw:razorpay:pay_3": -40_000,
    }
    assert {m.role for m in group.members} == {Role.PRINCIPAL}


def test_a_declared_residual_within_tolerance_is_matched_as_partial() -> None:
    # Five members: tolerance 2 x 5 = 10, and the payout is 7 short.
    txns = [txn(f"pay_{i}", 100_000, ref="utr_1") for i in range(5)]
    (group,), _ = grouping([a_payout("utr_1", 499_993)], txns)
    assert group.residual_minor == -7
    assert group.status == "partial"


def test_a_declared_residual_outside_tolerance_is_not_matched() -> None:
    txns = [txn(f"pay_{i}", 100_000, ref="utr_1") for i in range(5)]
    groups, evidence = grouping([a_payout("utr_1", 499_989)], txns)
    assert groups == ()
    (item,) = evidence
    assert item.kind is EvidenceKind.GROUPING_RESIDUAL
    assert item.subjects == ("payout:razorpay:utr_1",)
    assert item.detail["residual_minor"] == -11
    assert item.detail["tolerance_minor"] == 10
    assert item.detail["member_count"] == 5


def test_a_large_payout_uses_the_total_tolerance() -> None:
    # 400 members would allow 800 per member, but the total caps it at 500.
    txns = [txn(f"pay_{i:03}", 10_000, ref="utr_1") for i in range(400)]
    (group,), _ = grouping([a_payout("utr_1", 4_000_000 - 500)], txns)
    assert group.residual_minor == -500
    _, evidence = grouping([a_payout("utr_1", 4_000_000 - 501)], txns)
    assert kinds(evidence) == [EvidenceKind.GROUPING_RESIDUAL]


def test_a_reference_to_a_payout_that_is_not_in_the_report_is_evidence() -> None:
    groups, evidence = grouping([], [txn("pay_1", 100_000, ref="utr_gone")])
    assert groups == ()
    (item,) = evidence
    assert item.kind is EvidenceKind.UNKNOWN_PAYOUT
    assert item.subjects == ("gw:razorpay:pay_1",)
    assert item.detail == {"identifier": "utr_gone"}


def test_a_member_in_another_currency_stops_the_payout_from_grouping() -> None:
    usd = gateway("pay_2", 100_000, fee=0, tax=0, settle_currency="USD", currency="USD",
                  payout_ref="utr_1")  # fmt: skip
    groups, evidence = grouping([a_payout("utr_1", 200_000)], [txn("pay_1", 100_000,
                                ref="utr_1"), usd])  # fmt: skip
    assert groups == ()
    assert kinds(evidence) == [EvidenceKind.MISMATCHED_RECORDS]


# --- path 2: reconstruction ----------------------------------------------------------

UNIQUE = [170, 184, 365, 189, 314, 264, 306, 243, 45, 57, 148, 252]  # one subset to 756
TWICE = [272, 224, 94, 397, 185, 87, 260, 225, 30, 352, 49, 295]  # two subsets to 693
SCALE = 1_000


def unsettled(values: Sequence[int], prefix: str = "pay") -> list[GatewayRecord]:
    return [txn(f"{prefix}_{i:04}", v * SCALE) for i, v in enumerate(values)]


def test_a_payout_without_references_is_reconstructed_when_one_subset_fits() -> None:
    (group,), evidence = grouping([a_payout("utr_1", 756 * SCALE)], unsettled(UNIQUE))
    assert evidence == ()
    assert group.confidence_permille == Confidence.RECONSTRUCTED
    # 365 + 243 + 148: indices 2, 7 and 10.
    assert allocations(group, RecordType.GATEWAY_TXN) == {
        "gw:razorpay:pay_0002": 365_000,
        "gw:razorpay:pay_0007": 243_000,
        "gw:razorpay:pay_0010": 148_000,
    }
    assert group.residual_minor == 0


def test_sixty_candidates_with_two_valid_subsets_are_ambiguous_not_matched() -> None:
    # Twelve that can combine, and 48 each larger than the payout.
    large = [800 + i for i in range(48)]
    candidates = unsettled(TWICE + large)
    assert len(candidates) == 60
    groups, evidence = grouping([a_payout("utr_1", 693 * SCALE)], candidates)
    assert groups == ()
    (item,) = evidence
    assert item.kind is EvidenceKind.GROUPING_AMBIGUOUS
    assert item.subjects == ("payout:razorpay:utr_1",)
    assert item.detail["candidate_count"] == 60
    assert item.detail["target_minor"] == 693 * SCALE
    assert len(item.candidates) == 60


def test_no_fitting_subset_opens_an_undetermined_grouping() -> None:
    # More than all twelve together: no subset can reach it.
    target = 3_000 * SCALE + 7
    groups, evidence = grouping([a_payout("utr_1", target)], unsettled(UNIQUE))
    assert groups == ()
    (item,) = evidence
    assert item.kind is EvidenceKind.GROUPING_UNDETERMINED
    assert item.detail["reason"] == "no_subset"
    assert item.detail["candidate_count"] == 12
    assert item.detail["target_minor"] == target


def test_five_thousand_candidates_are_refused_in_under_a_second() -> None:
    rng = random.Random(3)  # noqa: S311 -- a reproducible draw
    candidates = [txn(f"pay_{i:05}", rng.randint(10_000, 5_000_000)) for i in range(5_000)]
    target = total(*(c.net_minor for c in candidates[:300]))
    started = time.perf_counter()
    groups, evidence = grouping([a_payout("utr_1", target)], candidates)
    assert time.perf_counter() - started < 1
    assert groups == ()
    (item,) = evidence
    assert item.kind is EvidenceKind.GROUPING_UNDETERMINED
    assert item.detail["reason"] == "too_many_candidates"
    assert item.detail["candidate_count"] == 5_000
    assert item.detail["target_minor"] == target


def test_candidates_outside_the_settlement_window_or_currency_are_not_considered() -> None:
    # Captured a day later, a transaction settles a day later: not this payout's.
    late = txn("pay_late", 1_000 * SCALE, day=1)
    usd = gateway("pay_usd", 1_000 * SCALE, fee=0, tax=0, currency="USD", settle_currency="USD")
    groups, evidence = grouping([a_payout("utr_1", 756 * SCALE)], [*unsettled(UNIQUE), late, usd])
    (group,) = groups
    assert "gw:razorpay:pay_late" not in allocations(group, RecordType.GATEWAY_TXN)
    assert evidence == ()


def test_two_payouts_that_would_claim_the_same_transactions_are_both_refused() -> None:
    candidates = unsettled(UNIQUE)
    payouts = [a_payout("utr_1", 756 * SCALE), a_payout("utr_2", 756 * SCALE)]
    groups, evidence = grouping(payouts, candidates)
    assert groups == ()
    assert kinds(evidence) == [EvidenceKind.GROUPING_AMBIGUOUS] * 2
    assert {e.detail["reason"] for e in evidence} == {"overlapping"}


def test_transactions_a_declared_payout_holds_are_not_reconstruction_candidates() -> None:
    declared = [txn("pay_d1", 756 * SCALE, ref="utr_1")]
    payouts = [a_payout("utr_1", 756 * SCALE), a_payout("utr_2", 756 * SCALE)]
    groups, evidence = grouping(payouts, [*declared, *unsettled(UNIQUE)])
    assert len(groups) == 2
    assert evidence == ()


# --- path 3: split allocation ---------------------------------------------------------


def split_day() -> tuple[list[PayoutRecord], list[GatewayRecord]]:
    """A refund of 500.00 deducted 300.00 from utr_a and 200.00 from utr_b."""
    txns = [
        txn("pay_a1", 600_000, ref="utr_a"),
        txn("pay_a2", 400_000, ref="utr_a"),
        txn("pay_b1", 900_000, ref="utr_b"),
        txn("rfnd_1", -50_000),
    ]
    return [a_payout("utr_a", 970_000), a_payout("utr_b", 880_000)], txns


def test_a_refund_split_across_two_payouts_is_two_member_rows_summing_to_the_refund() -> None:
    groups, evidence = grouping(*split_day())
    by_payout = {next(iter(allocations(g, RecordType.PAYOUT))): g for g in groups}
    refund = "gw:razorpay:rfnd_1"
    rows = {p: allocations(g, RecordType.GATEWAY_TXN)[refund] for p, g in by_payout.items()}
    assert rows == {"payout:razorpay:utr_a": -30_000, "payout:razorpay:utr_b": -20_000}
    assert total(*rows.values()) == -50_000
    assert all(g.residual_minor == 0 for g in groups)
    assert all(g.confidence_permille == Confidence.SPLIT for g in groups)
    assert evidence == ()


def test_a_split_that_does_not_balance_is_not_allocated() -> None:
    payouts, txns = split_day()
    txns[-1] = txn("rfnd_1", -60_000)  # 600.00 of refund for 500.00 of gaps
    groups, evidence = grouping(payouts, txns)
    assert groups == ()
    assert sorted(kinds(evidence)) == sorted(
        [EvidenceKind.SPLIT_UNBALANCED, EvidenceKind.GROUPING_RESIDUAL,
         EvidenceKind.GROUPING_RESIDUAL]
    )  # fmt: skip
    unbalanced = next(e for e in evidence if e.kind is EvidenceKind.SPLIT_UNBALANCED)
    assert unbalanced.detail == {"unassigned_minor": -60_000, "gap_minor": -50_000}


def test_several_refunds_sharing_gaps_are_allocated_by_order_and_say_so() -> None:
    payouts, txns = split_day()
    txns[-1:] = [txn("rfnd_1", -35_000), txn("rfnd_2", -15_000)]
    groups, evidence = grouping(payouts, txns)
    assert len(groups) == 2
    # rfnd_1 fills utr_a's 300.00 and 50.00 of utr_b; rfnd_2 the rest of utr_b.
    rows = sorted(
        (m.natural_key, next(iter(allocations(g, RecordType.PAYOUT))), m.allocated_minor)
        for g in groups
        for m in g.members
        if m.natural_key.startswith("gw:razorpay:rfnd")
    )
    assert rows == [
        ("gw:razorpay:rfnd_1", "payout:razorpay:utr_a", -30_000),
        ("gw:razorpay:rfnd_1", "payout:razorpay:utr_b", -5_000),
        ("gw:razorpay:rfnd_2", "payout:razorpay:utr_b", -15_000),
    ]
    (item,) = evidence
    assert item.kind is EvidenceKind.SPLIT_BY_ORDER
    assert item.subjects == ("gw:razorpay:rfnd_1", "gw:razorpay:rfnd_2")
    assert item.candidates == ("payout:razorpay:utr_a", "payout:razorpay:utr_b")


def test_grouping_output_keeps_both_invariants() -> None:
    payouts, txns = split_day()
    groups, _ = grouping(payouts, txns)
    records = Records(gateway=tuple(txns), payouts=tuple(payouts))
    assert check_allocations(groups, records, RULES_HERE) == ()


def test_input_order_does_not_change_the_groups() -> None:
    payouts, txns = split_day()
    first, _ = grouping(payouts, txns)
    rng = random.Random(11)  # noqa: S311 -- a reproducible draw
    for _ in range(5):
        rng.shuffle(txns)
        rng.shuffle(payouts)
        again, _ = grouping(payouts, txns)
        assert [g.fingerprint for g in again] == [g.fingerprint for g in first]


# --- path 3 on the bank leg: one payout, several credits --------------------------------


def test_a_payout_credited_by_two_bank_lines_is_one_group() -> None:
    a = payout("utr_1", 1_000_000, net=1_000_000)
    records = Records(
        payouts=(a,),
        bank=(bank("st_1", 600_000, utr="utr_1"), bank("st_2", 400_000, utr="utr_1")),
    )
    result = run_cascade(records, RULES_HERE)
    (group,) = [g for g in result.groups if g.leg is Leg.PAYOUT_BANK]
    assert group.stage is Stage.GROUPING
    assert allocations(group, RecordType.BANK) == {"bank:hdfc:st_1": 600_000,
                                                    "bank:hdfc:st_2": 400_000}  # fmt: skip
    assert group.residual_minor == 0
    assert result.unmatched == frozenset()


def test_a_duplicated_bank_credit_is_not_split() -> None:
    # Two lines each for the whole payout: one is a duplicate, and which is unknowable.
    a = payout("utr_1", 1_000_000, net=1_000_000)
    records = Records(
        payouts=(a,),
        bank=(bank("st_1", 1_000_000, utr="utr_1"), bank("st_2", 1_000_000, utr="utr_1")),
    )
    result = run_cascade(records, RULES_HERE)
    assert [g for g in result.groups if g.leg is Leg.PAYOUT_BANK] == []
    assert {"bank:hdfc:st_1", "bank:hdfc:st_2"} <= result.unmatched


def test_the_cascade_groups_gateway_transactions_into_payouts() -> None:
    payouts, txns = split_day()
    result = run_cascade(Records(gateway=tuple(txns), payouts=tuple(payouts)), RULES_HERE)
    assert {g.leg for g in result.groups} == {Leg.GATEWAY_PAYOUT}
    assert payouts[0].expected_credit_date == CREDIT_DAY
