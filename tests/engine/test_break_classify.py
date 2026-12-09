"""Break detection and classification on hand-built days, through the real cascade.

One scenario per cause in the taxonomy, with the numbers worked by hand, then the
boundaries and the cases that must stay unclassified. A break matching no
signature is UNCLASSIFIED: a valid outcome, never a guess.
"""

from __future__ import annotations

import dataclasses
import random
from datetime import UTC, date, datetime, timedelta

import pytest
from engine_factories import (
    CREDIT_DAY,
    NOON,
    RULES,
    bank,
    gateway,
    ledger,
    payout,
)

from recon.breaks.classify import SIGNATURES, Part
from recon.breaks.detect import Break, Severity, detect_breaks, severity_for
from recon.engine.cascade import run_cascade
from recon.engine.model import EvidenceKind, Leg
from recon.engine.records import BankRecord, GatewayRecord, LedgerRecord, PayoutRecord, Records
from recon.money import total
from recon.rules.loader import config_hash
from recon.rules.schema import Cause

AFTER_CUTOFF = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)  # 23:30 in Asia/Kolkata, cutoff is 23:00


def settled(*txns: GatewayRecord, utr: str = "utr_1") -> tuple[PayoutRecord, BankRecord]:
    """The payout those transactions were declared in, and the bank credit that paid it."""
    net = total(*(t.net_minor for t in txns))
    return payout(utr, net, net=net), bank(f"st_{utr}", net, utr=utr)


def breaks_of(records: Records) -> tuple[Break, ...]:
    return detect_breaks(records, run_cascade(records, RULES), RULES)


def only(records: Records) -> Break:
    found = breaks_of(records)
    assert len(found) == 1, [(b.cause.value, b.subjects) for b in found]
    return found[0]


def day(
    *, led: list[LedgerRecord], gw: list[GatewayRecord], extra_gw: list[GatewayRecord] | None = None
) -> Records:
    """Ledger and gateway rows, with the payout and bank credit that settle ``gw``."""
    declared = [*gw, *(extra_gw or [])]
    po, bk = settled(*declared)
    return Records(ledger=tuple(led), gateway=tuple(declared), payouts=(po,), bank=(bk,))


LE = "ledger:internal:"
GW = "gw:razorpay:"


# --- the eleven causes ---------------------------------------------------------------------


def test_fee_the_gateway_withheld_a_fee_its_line_does_not_report() -> None:
    # Gross 10,000.00; the rule's 2% is 200.00. The line shows no fee, yet net is gross less it.
    led = ledger("le_1", 1_000_000, ref="pay_1")
    gw = gateway("pay_1", 1_000_000, fee=0, tax=0, net=980_000, payout_ref="utr_1")
    found = only(day(led=[led], gw=[gw]))
    assert found.cause is Cause.FEE
    assert found.amount_minor == -20_000
    assert found.currency == "INR"
    assert found.subjects == (GW + "pay_1", LE + "le_1")


def test_fee_tax_the_residual_is_tax_on_the_fee_never_on_the_gross() -> None:
    # Fee 200.00 is reported; the 36.00 GST on it (18% of the fee, not of 10,000.00) is not.
    led = ledger("le_1", 1_000_000, ref="pay_1")
    gw = gateway("pay_1", 1_000_000, fee=20_000, tax=0, net=976_400, payout_ref="utr_1")
    found = only(day(led=[led], gw=[gw]))
    assert found.cause is Cause.FEE_TAX
    assert found.amount_minor == -3_600
    names = {p.name: p.value for p in found.classification.decomposition}
    assert names["unreported_minor"] == 3_600
    assert names["expected_tax_minor"] == 3_600
    assert names["tax_bps_used"] == RULES.fees[0].tax.rate_bps


def test_fee_tax_is_not_claimed_when_the_residual_is_tax_on_the_gross() -> None:
    # 18% of the gross (1,800.00) is what a system that got the base wrong would expect.
    led = ledger("le_1", 1_000_000, ref="pay_1")
    gw = gateway("pay_1", 1_000_000, fee=20_000, tax=0, net=800_000, payout_ref="utr_1")
    assert only(day(led=[led], gw=[gw])).cause is Cause.UNCLASSIFIED


def test_rounding_one_paisa_between_per_row_and_rule() -> None:
    # Gross 349.50: fee 6.99, tax on it 1.2582. The rule rounds half-up to 1.26; this line has 1.25.
    led = ledger("le_1", 34_950, ref="pay_1")
    gw = gateway("pay_1", 34_950, fee=699, tax=125, net=34_126, payout_ref="utr_1")
    found = only(day(led=[led], gw=[gw]))
    assert found.cause is Cause.ROUNDING
    assert found.amount_minor == 1  # gateway net less the rule's expected net


def test_rounding_stops_at_the_absorb_limit() -> None:
    absorb = RULES.tolerances.rounding_absorb_minor
    led = ledger("le_1", 34_950, ref="pay_1")
    near = gateway("pay_1", 34_950, fee=699, tax=126 - absorb, net=34_125 + absorb,
                   payout_ref="utr_1")  # fmt: skip
    assert only(day(led=[led], gw=[near])).cause is Cause.ROUNDING
    far = gateway("pay_1", 34_950, fee=699, tax=126 - absorb - 1, net=34_125 + absorb + 1,
                  payout_ref="utr_1")  # fmt: skip
    assert only(day(led=[led], gw=[far])).cause is Cause.UNCLASSIFIED


def test_duplicate_two_ledger_rows_share_one_gateway_payment_id() -> None:
    first = ledger("le_1", 500_000, ref="pay_1")
    second = ledger("le_2", 500_000, ref="pay_1", at=NOON + timedelta(seconds=4))
    gw = gateway("pay_1", 500_000, payout_ref="utr_1")
    found = only(day(led=[first, second], gw=[gw]))
    assert found.cause is Cause.DUPLICATE
    assert found.amount_minor == -500_000
    assert found.subjects == (GW + "pay_1", LE + "le_1", LE + "le_2")
    # The later row is the redelivery; the earlier one is kept.
    assert Part("duplicate_row", LE + "le_2") in found.classification.decomposition
    assert Part("kept_row", LE + "le_1") in found.classification.decomposition


def test_duplicate_needs_the_two_rows_to_agree() -> None:
    first = ledger("le_1", 500_000, ref="pay_1")
    second = ledger("le_2", 400_000, ref="pay_1", at=NOON + timedelta(seconds=4))
    gw = gateway("pay_1", 500_000, payout_ref="utr_1")
    assert only(day(led=[first, second], gw=[gw])).cause is Cause.UNCLASSIFIED


def test_chargeback_a_debit_is_a_capture_plus_a_fixed_fee_plus_tax_on_it() -> None:
    # 4,200.00 reversed, a 1,500.00 chargeback fee, and 270.00 GST on that fee: 5,970.00 gone.
    led = ledger("le_1", 2_000_000, ref="pay_1")
    capture = gateway("pay_1", 2_000_000, payout_ref="utr_1")
    chargeback = gateway("chbk_1", -420_000, fee=150_000, tax=27_000, event="chargeback",
                         payout_ref="utr_1", order="order_9")  # fmt: skip
    found = only(day(led=[led], gw=[capture], extra_gw=[chargeback]))
    assert found.cause is Cause.CHARGEBACK
    assert found.amount_minor == -597_000
    assert found.subjects == (GW + "chbk_1",)
    names = {p.name: p.value for p in found.classification.decomposition}
    assert names["original_capture_minor"] == 420_000
    assert names["chargeback_fee_minor"] == RULES.chargeback.fixed_fee_minor
    assert names["tax_on_fee_minor"] == 27_000


def test_chargeback_with_the_wrong_penalty_is_not_one() -> None:
    led = ledger("le_1", 2_000_000, ref="pay_1")
    capture = gateway("pay_1", 2_000_000, payout_ref="utr_1")
    odd = gateway("chbk_1", -420_000, fee=100_000, tax=18_000, event="chargeback",
                  payout_ref="utr_1")  # fmt: skip
    found = only(day(led=[led], gw=[capture], extra_gw=[odd]))
    assert found.cause is Cause.UNCLASSIFIED


def test_fx_rate_the_gross_delta_is_units_times_the_rate_difference() -> None:
    # USD 120.00 booked at 88.10 is 10,572.00; the gateway converted at 88.40 to 10,608.00.
    led = ledger("le_1", 12_000, ref="pay_1", currency="USD", rate=881_000)
    gw = gateway("pay_1", 1_060_800, currency="USD", settle_currency="INR", rate=884_000,
                 instrument="card", scope="international", payout_ref="utr_1")  # fmt: skip
    found = only(day(led=[led], gw=[gw]))
    assert found.cause is Cause.FX_RATE
    assert found.amount_minor == 3_600
    assert found.currency == "INR"
    names = {p.name: p.value for p in found.classification.decomposition}
    assert names["units_minor"] == 12_000
    assert names["booked_gross_minor"] == 1_057_200
    assert names["gateway_gross_minor"] == 1_060_800


def test_fx_rate_needs_the_gateways_own_rate_to_explain_its_gross() -> None:
    led = ledger("le_1", 12_000, ref="pay_1", currency="USD", rate=881_000)
    gw = gateway("pay_1", 1_061_900, currency="USD", settle_currency="INR", rate=884_000,
                 instrument="card", scope="international", payout_ref="utr_1")  # fmt: skip
    assert only(day(led=[led], gw=[gw])).cause is Cause.UNCLASSIFIED


def test_refund_partial_a_negative_amount_matching_part_of_an_earlier_capture() -> None:
    cap_l = ledger("le_1", 1_000_000, ref="pay_1", order="order_1")
    cap_g = gateway("pay_1", 1_000_000, payout_ref="utr_1", order="order_1")
    ref_l = ledger("le_2", -300_000, ref="rfnd_1", event="refund", order="order_1")
    ref_g = gateway("rfnd_1", -300_000, fee=0, tax=0, event="refund", payout_ref="utr_1",
                    order="order_1")  # fmt: skip
    found = only(day(led=[cap_l, ref_l], gw=[cap_g, ref_g]))
    assert found.cause is Cause.REFUND_PARTIAL
    assert found.amount_minor == -300_000
    assert found.subjects == (GW + "rfnd_1", LE + "le_2")
    names = {p.name: p.value for p in found.classification.decomposition}
    assert names["original_capture_minor"] == 1_000_000
    assert names["refunded_part_minor"] == 300_000


@pytest.mark.parametrize(
    ("refund", "order"),
    [(-300_000, "order_elsewhere"), (-1_000_000, "order_1"), (-1_200_000, "order_1")],
    ids=["no capture on the order", "refund equals the capture", "refund exceeds the capture"],
)
def test_a_refund_that_is_not_part_of_an_identifiable_capture_is_unclassified(
    refund: int, order: str
) -> None:
    cap_l = ledger("le_1", 1_000_000, ref="pay_1", order="order_1")
    cap_g = gateway("pay_1", 1_000_000, payout_ref="utr_1", order="order_1")
    ref_l = ledger("le_2", refund, ref="rfnd_1", event="refund", order=order)
    ref_g = gateway("rfnd_1", refund, fee=0, tax=0, event="refund", payout_ref="utr_1",
                    order=order)  # fmt: skip
    found = breaks_of(day(led=[cap_l, ref_l], gw=[cap_g, ref_g]))
    assert [b.cause for b in found] == [Cause.UNCLASSIFIED]


def test_timing_cutoff_captured_after_the_cutoff_amount_exact_not_yet_settled() -> None:
    led = ledger("le_1", 500_000, ref="pay_1", at=AFTER_CUTOFF)
    gw = gateway("pay_1", 500_000, at=AFTER_CUTOFF)  # names no payout
    found = only(Records(ledger=(led,), gateway=(gw,)))
    assert found.cause is Cause.TIMING_CUTOFF
    assert found.amount_minor == 0
    assert found.subjects == (GW + "pay_1",)
    names = {p.name: p.value for p in found.classification.decomposition}
    assert names["settles_on"] == "2026-12-04"  # the next cycle, two business days on


def test_an_unsettled_capture_before_the_cutoff_is_not_a_timing_break() -> None:
    led = ledger("le_1", 500_000, ref="pay_1", at=NOON)
    gw = gateway("pay_1", 500_000, at=NOON)
    assert only(Records(ledger=(led,), gateway=(gw,))).cause is Cause.UNCLASSIFIED


def test_timing_bank_a_payout_with_a_utr_and_no_credit_in_the_lag_window() -> None:
    led = ledger("le_1", 500_000, ref="pay_1")
    gw = gateway("pay_1", 500_000, payout_ref="utr_1")
    po, _ = settled(gw)
    found = only(Records(ledger=(led,), gateway=(gw,), payouts=(po,)))
    assert found.cause is Cause.TIMING_BANK
    assert found.amount_minor == -po.net_minor
    assert found.subjects == (po.natural_key,)
    names = {p.name: p.value for p in found.classification.decomposition}
    assert names["window_start"] == CREDIT_DAY.isoformat()
    assert names["window_end"] == "2026-12-07"  # two business days after Thursday 3 December


def test_timing_bank_gives_way_once_the_statement_runs_past_the_window() -> None:
    led = ledger("le_1", 500_000, ref="pay_1")
    gw = gateway("pay_1", 500_000, payout_ref="utr_1")
    po, _ = settled(gw)
    later = bank("st_late", 12_345, value_date=date(2026, 12, 20))
    found = breaks_of(Records(ledger=(led,), gateway=(gw,), payouts=(po,), bank=(later,)))
    by_subject = {b.subjects: b.cause for b in found}
    assert by_subject[(po.natural_key,)] is Cause.UNCLASSIFIED
    assert by_subject[(later.natural_key,)] is Cause.UNIDENTIFIED


def test_bank_charge_a_small_debit_with_no_counterpart() -> None:
    found = only(Records(bank=(bank("st_1", -1_770),)))
    assert found.cause is Cause.BANK_CHARGE
    assert found.amount_minor == -1_770
    assert found.currency == "INR"


def test_bank_charge_stops_at_the_rule_files_limit() -> None:
    limit = RULES.bank_charge.max_abs_minor
    assert only(Records(bank=(bank("st_1", -limit),))).cause is Cause.BANK_CHARGE
    assert only(Records(bank=(bank("st_1", -limit - 1),))).cause is Cause.UNIDENTIFIED


def test_a_small_debit_that_carries_a_utr_is_not_a_bank_charge() -> None:
    assert only(Records(bank=(bank("st_1", -1_770, utr="utr_x"),))).cause is Cause.UNIDENTIFIED


def test_unidentified_an_unmatched_bank_credit() -> None:
    found = only(Records(bank=(bank("st_1", 1_500_000),)))
    assert found.cause is Cause.UNIDENTIFIED
    assert found.amount_minor == 1_500_000


# --- unclassified is an outcome, not a failure ------------------------------------------------


def test_a_ledger_row_nothing_explains_is_unclassified() -> None:
    found = only(Records(ledger=(ledger("le_1", 123_456),)))
    assert found.cause is Cause.UNCLASSIFIED
    assert found.amount_minor == 123_456
    assert found.classification.confidence_permille == 0
    assert found.classification.decomposition == ()
    # It says what was tried first, for the analyst who opens it.
    assert [a.cause for a in found.classification.tried] == [c for c, _ in SIGNATURES]
    assert all(a.reason for a in found.classification.tried)


def test_identical_candidates_make_one_unclassified_break_that_names_them_all() -> None:
    led = [ledger("le_1", 700_000), ledger("le_2", 700_000)]
    gw = [gateway("pay_1", 700_000), gateway("pay_2", 700_000)]
    found = only(Records(ledger=tuple(led), gateway=tuple(gw)))
    assert found.cause is Cause.UNCLASSIFIED
    assert len(found.subjects) == 4
    reasons = {r.reason for r in found.evidence.rejections}
    assert EvidenceKind.AMBIGUOUS_CANDIDATES in reasons
    # Every ledger row was refused against both gateway rows, and says so.
    pairs = {(r.subject, r.candidate) for r in found.evidence.rejections}
    assert (LE + "le_1", GW + "pay_1") in pairs
    assert (LE + "le_1", GW + "pay_2") in pairs


def test_a_payout_whose_grouping_could_not_be_determined_opens_a_break_saying_so() -> None:
    # A payout no transaction names, and twelve unsettled candidates that cannot sum to it.
    candidates = [gateway(f"pay_{i:02}", 100_000 + i * 1_000) for i in range(12)]
    po = payout("utr_1", 3_000_007, net=3_000_007)
    credit = bank("st_1", 3_000_007, utr="utr_1")
    found = breaks_of(Records(gateway=tuple(candidates), payouts=(po,), bank=(credit,)))
    mine = next(b for b in found if b.subjects == (po.natural_key,))
    assert mine.cause is Cause.UNCLASSIFIED
    (finding,) = [f for f in mine.evidence.findings if f.kind is EvidenceKind.GROUPING_UNDETERMINED]
    assert finding.detail["candidate_count"] == 12
    assert finding.detail["target_minor"] == 3_000_007
    assert Leg.GATEWAY_PAYOUT in mine.evidence.legs


# --- partially matched amounts ---------------------------------------------------------------


def partial(difference: int) -> Break:
    # No reference on the ledger row, so the tolerance stage matches on amount and date.
    led = ledger("le_1", 1_000_000)
    gw = gateway("pay_1", 1_000_000 + difference, payout_ref="utr_1")
    return only(day(led=[led], gw=[gw]))


def test_a_residual_within_the_absorb_limit_is_rounding() -> None:
    found = partial(RULES.tolerances.rounding_absorb_minor)
    assert found.cause is Cause.ROUNDING
    assert found.amount_minor == RULES.tolerances.rounding_absorb_minor  # gateway less ledger


def test_a_residual_beyond_the_absorb_limit_is_unclassified_but_still_a_break() -> None:
    found = partial(RULES.tolerances.rounding_absorb_minor + 1)
    assert found.cause is Cause.UNCLASSIFIED
    assert found.amount_minor == RULES.tolerances.rounding_absorb_minor + 1
    assert Leg.LEDGER_GATEWAY in found.evidence.legs


def test_a_fully_matched_day_has_no_breaks() -> None:
    led = ledger("le_1", 500_000, ref="pay_1")
    gw = gateway("pay_1", 500_000, payout_ref="utr_1")
    assert breaks_of(day(led=[led], gw=[gw])) == ()


# --- identity, order and policy --------------------------------------------------------------


def test_the_signatures_are_tried_from_the_most_specific_to_the_loosest() -> None:
    assert [cause for cause, _ in SIGNATURES] == [
        Cause.DUPLICATE, Cause.CHARGEBACK, Cause.FX_RATE, Cause.REFUND_PARTIAL,
        Cause.FEE_TAX, Cause.FEE, Cause.TIMING_CUTOFF, Cause.TIMING_BANK,
        Cause.BANK_CHARGE, Cause.ROUNDING, Cause.UNIDENTIFIED,
    ]  # fmt: skip


def test_the_amount_moving_does_not_move_the_break() -> None:
    def fee_break(gross: int) -> Break:
        fee = gross // 50  # the rule's 2%, worked by hand
        led = ledger("le_1", gross, ref="pay_1")
        gw = gateway("pay_1", gross, fee=0, tax=0, net=gross - fee, payout_ref="utr_1")
        return only(day(led=[led], gw=[gw]))

    small, large = fee_break(1_000_000), fee_break(2_000_000)
    assert small.cause is large.cause is Cause.FEE
    assert small.amount_minor != large.amount_minor
    assert small.fingerprint == large.fingerprint


def test_a_different_cause_on_the_same_subjects_is_a_different_break() -> None:
    led = ledger("le_1", 1_000_000, ref="pay_1")
    fee = gateway("pay_1", 1_000_000, fee=0, tax=0, net=980_000, payout_ref="utr_1")
    fee_tax = gateway("pay_1", 1_000_000, fee=20_000, tax=0, net=976_400, payout_ref="utr_1")
    assert (
        only(day(led=[led], gw=[fee])).fingerprint != only(day(led=[led], gw=[fee_tax])).fingerprint
    )


def test_input_order_changes_nothing() -> None:
    led = [ledger("le_1", 1_000_000, ref="pay_1"), ledger("le_2", 123_456),
           ledger("le_3", 700_000), ledger("le_4", 700_000)]  # fmt: skip
    gw = [gateway("pay_1", 1_000_000, fee=0, tax=0, net=980_000, payout_ref="utr_1"),
          gateway("pay_2", 700_000), gateway("pay_3", 700_000)]  # fmt: skip
    records = day(led=led, gw=gw[:1])
    records = dataclasses.replace(records, gateway=(*records.gateway, *gw[1:]))
    expected = [(b.fingerprint, b.cause, b.amount_minor) for b in breaks_of(records)]
    assert len(expected) >= 3
    rng = random.Random(4)  # noqa: S311 -- a reproducible shuffle
    for _ in range(5):
        shuffled = Records(
            ledger=tuple(rng.sample(records.ledger, len(records.ledger))),
            gateway=tuple(rng.sample(records.gateway, len(records.gateway))),
            payouts=records.payouts,
            bank=records.bank,
        )
        assert [(b.fingerprint, b.cause, b.amount_minor) for b in breaks_of(shuffled)] == expected


def test_no_record_is_in_two_breaks() -> None:
    led = [ledger("le_1", 700_000), ledger("le_2", 700_000), ledger("le_3", 123_456)]
    gw = [gateway("pay_1", 700_000), gateway("pay_2", 700_000)]
    found = breaks_of(Records(ledger=tuple(led), gateway=tuple(gw), bank=(bank("st_1", 9_999),)))
    keys = [k for b in found for k in b.subjects]
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize(
    ("cause", "severity"),
    [
        (Cause.ROUNDING, Severity.LOW),  # policy.auto_resolve
        (Cause.FEE, Severity.LOW),
        (Cause.CHARGEBACK, Severity.HIGH),  # policy.require_approval
        (Cause.UNIDENTIFIED, Severity.HIGH),
        (Cause.FX_RATE, Severity.HIGH),
        (Cause.REFUND_PARTIAL, Severity.HIGH),
        (Cause.FEE_TAX, Severity.MEDIUM),  # in neither list
        (Cause.UNCLASSIFIED, Severity.MEDIUM),
    ],
)
def test_severity_comes_from_the_policy_section_not_from_the_code(
    cause: Cause, severity: Severity
) -> None:
    assert severity_for(cause, RULES) is severity


def test_a_break_carries_the_rule_values_it_was_judged_by() -> None:
    found = only(Records(ledger=(ledger("le_1", 123_456),)))
    values = found.evidence.rule_values
    assert values.rule_set_id == RULES.rule_set.id
    assert values.rule_version == RULES.rule_set.version == found.rule_version
    assert values.config_hash == config_hash(RULES)
    consulted = dict(values.values)
    assert consulted["tolerances.rounding_absorb_minor"] == RULES.tolerances.rounding_absorb_minor
    assert consulted["bank_charge.max_abs_minor"] == RULES.bank_charge.max_abs_minor
    assert consulted["settlement.lag_days"] == RULES.settlement.lag_days


def test_every_break_lists_its_subjects_in_natural_key_order() -> None:
    led = [ledger("le_2", 700_000), ledger("le_1", 700_000)]
    gw = [gateway("pay_2", 700_000), gateway("pay_1", 700_000)]
    found = only(Records(ledger=tuple(led), gateway=tuple(gw)))
    assert list(found.subjects) == sorted(found.subjects)
