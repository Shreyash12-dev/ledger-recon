"""Evidence assembly: which records are a break, which belong together, and what is known of them.

A break is a connected set of records the cascade could not explain: unmatched on
a leg, or in a group that still carries a residual. Records are joined when a
stage's own evidence says they were considered together (a shared identifier, a
disagreeing pair, candidates it could not choose between).
"""

from __future__ import annotations

import json
from datetime import date

from engine_factories import RULES, bank, gateway, ledger, payout

from recon.breaks.evidence import BreakEvidence, build_break_evidence, evidence_payload
from recon.engine.cascade import run_cascade
from recon.engine.model import EvidenceKind, Leg, Stage
from recon.engine.records import Records
from recon.rules.loader import config_hash


def evidence_of(records: Records) -> tuple[BreakEvidence, ...]:
    return build_break_evidence(records, run_cascade(records, RULES), RULES)


def keys_of(found: tuple[BreakEvidence, ...]) -> list[tuple[str, ...]]:
    return [e.keys for e in found]


def test_a_matched_day_has_no_evidence() -> None:
    led = ledger("le_1", 500_000, ref="pay_1")
    gw = gateway("pay_1", 500_000, payout_ref="utr_1")
    po = payout("utr_1", gw.net_minor, net=gw.net_minor)
    credit = bank("st_1", gw.net_minor, utr="utr_1")
    assert evidence_of(Records(ledger=(led,), gateway=(gw,), payouts=(po,), bank=(credit,))) == ()


def test_unrelated_unmatched_records_are_separate_evidence() -> None:
    found = evidence_of(Records(ledger=(ledger("le_1", 123_456),), bank=(bank("st_1", 9_999),)))
    assert keys_of(found) == [("bank:hdfc:st_1",), ("ledger:internal:le_1",)]


def test_a_pair_the_exact_stage_refused_is_one_piece_of_evidence() -> None:
    led = ledger("le_1", 1_000_000, ref="pay_1")
    gw = gateway("pay_1", 1_000_000, fee=0, tax=0, net=980_000, payout_ref="utr_1")
    po = payout("utr_1", gw.net_minor, net=gw.net_minor)
    credit = bank("st_1", gw.net_minor, utr="utr_1")
    (item,) = evidence_of(Records(ledger=(led,), gateway=(gw,), payouts=(po,), bank=(credit,)))
    assert item.keys == ("gw:razorpay:pay_1", "ledger:internal:le_1")
    assert item.legs == (Leg.LEDGER_GATEWAY,)
    (finding,) = item.findings
    assert finding.kind is EvidenceKind.AMOUNT_DISAGREES
    # Both records were considered against each other, and neither was accepted.
    (rejection,) = item.rejections
    assert {rejection.subject, rejection.candidate} == set(item.keys)
    assert (rejection.stage, rejection.reason) == (Stage.EXACT, EvidenceKind.AMOUNT_DISAGREES)


def test_the_deltas_the_stages_observed_are_kept() -> None:
    led = ledger("le_1", 1_000_000, ref="pay_1")
    gw = gateway("pay_1", 1_000_000, fee=0, tax=0, net=980_000, payout_ref="utr_1")
    po = payout("utr_1", gw.net_minor, net=gw.net_minor)
    credit = bank("st_1", gw.net_minor, utr="utr_1")
    (item,) = evidence_of(Records(ledger=(led,), gateway=(gw,), payouts=(po,), bank=(credit,)))
    observed = {d.name: d.amount_minor for d in item.deltas}
    assert observed["exact.amount_disagrees.reported_net_minor"] == 980_000
    assert observed["exact.amount_disagrees.expected_net_minor"] == 976_400


def test_a_record_matched_on_one_leg_but_not_another_is_still_a_subject() -> None:
    # Matched to its ledger row, yet in no payout: the gateway line is what is open.
    led = ledger("le_1", 500_000, ref="pay_1")
    gw = gateway("pay_1", 500_000)
    (item,) = evidence_of(Records(ledger=(led,), gateway=(gw,)))
    assert item.keys == ("gw:razorpay:pay_1",)
    assert item.legs == (Leg.GATEWAY_PAYOUT,)
    # The group it did join is on the evidence, so a classifier can see it agreed.
    assert [g.leg for g in item.matched] == [Leg.LEDGER_GATEWAY]


def test_a_group_that_still_has_a_residual_is_a_subject_on_both_sides() -> None:
    led = ledger("le_1", 1_000_000)  # no reference: matched on amount and date
    gw = gateway("pay_1", 1_000_050, payout_ref="utr_1")
    po = payout("utr_1", gw.net_minor, net=gw.net_minor)
    credit = bank("st_1", gw.net_minor, utr="utr_1")
    (item,) = evidence_of(Records(ledger=(led,), gateway=(gw,), payouts=(po,), bank=(credit,)))
    assert item.keys == ("gw:razorpay:pay_1", "ledger:internal:le_1")
    assert {d.name: d.amount_minor for d in item.deltas}[
        "ledger_gateway.tolerance.residual_minor"
    ] == -50


def test_same_order_records_outside_the_break_are_related_not_subjects() -> None:
    cap_l = ledger("le_1", 1_000_000, ref="pay_1", order="order_1")
    cap_g = gateway("pay_1", 1_000_000, payout_ref="utr_1", order="order_1")
    ref_l = ledger("le_2", -300_000, ref="rfnd_1", event="refund", order="order_1")
    ref_g = gateway("rfnd_1", -300_000, fee=0, tax=0, event="refund", payout_ref="utr_1",
                    order="order_1")  # fmt: skip
    net = cap_g.net_minor + ref_g.net_minor
    po, credit = payout("utr_1", net, net=net), bank("st_1", net, utr="utr_1")
    (item,) = evidence_of(
        Records(ledger=(cap_l, ref_l), gateway=(cap_g, ref_g), payouts=(po,), bank=(credit,))
    )
    assert item.keys == ("gw:razorpay:rfnd_1", "ledger:internal:le_2")
    assert [r.natural_key for r in item.related] == ["gw:razorpay:pay_1", "ledger:internal:le_1"]


def test_unbalanced_refunds_are_not_glued_into_one_break() -> None:
    # Two refunds whose split cannot balance the payouts' gaps: each stays its own break.
    caps = [gateway(f"pay_{n}", 1_000_000, payout_ref=f"utr_{n}") for n in (1, 2)]
    refunds_g = [
        gateway(f"rfnd_{n}", -100_000, fee=0, tax=0, event="refund", order=f"o_{n}") for n in (1, 2)
    ]
    refunds_l = [
        ledger(f"le_r{n}", -100_000, ref=f"rfnd_{n}", event="refund", order=f"o_{n}")
        for n in (1, 2)
    ]
    # Each payout is 3,000.00 short of its transaction: far more than the refunds explain.
    payouts = [payout(f"utr_{n}", caps[0].net_minor, net=caps[0].net_minor - 300_000)
               for n in (1, 2)]  # fmt: skip
    found = evidence_of(
        Records(
            ledger=tuple(refunds_l),
            gateway=(*caps, *refunds_g),
            payouts=tuple(payouts),
        )
    )
    refund_pieces = [e.keys for e in found if any("rfnd_" in k for k in e.keys)]
    assert refund_pieces == [
        ("gw:razorpay:rfnd_1", "ledger:internal:le_r1"),
        ("gw:razorpay:rfnd_2", "ledger:internal:le_r2"),
    ]
    kinds = {f.kind for e in found for f in e.findings}
    assert EvidenceKind.SPLIT_UNBALANCED in kinds


def test_the_statement_end_is_the_latest_value_date_on_the_bank_lines() -> None:
    lines = (bank("st_1", 100, value_date=date(2026, 12, 3)),
             bank("st_2", 200, value_date=date(2026, 12, 9)))  # fmt: skip
    (first, second) = evidence_of(Records(bank=lines))
    assert first.statement_end == second.statement_end == date(2026, 12, 9)
    assert evidence_of(Records(ledger=(ledger("le_1", 5),)))[0].statement_end is None


def test_the_rule_values_name_the_version_and_hash_they_came_from() -> None:
    (item,) = evidence_of(Records(ledger=(ledger("le_1", 123_456),)))
    values = item.rule_values
    assert (values.rule_set_id, values.rule_version) == (RULES.rule_set.id, RULES.rule_set.version)
    assert values.config_hash == config_hash(RULES)
    names = [name for name, _ in values.values]
    assert names == sorted(names)
    assert "tolerances.exact_id.amount_minor" in names


def test_the_payload_is_plain_json_and_states_each_candidate_once() -> None:
    led = [ledger("le_1", 700_000), ledger("le_2", 700_000)]
    gw = [gateway("pay_1", 700_000), gateway("pay_2", 700_000)]
    (item,) = evidence_of(Records(ledger=tuple(led), gateway=tuple(gw)))
    payload = evidence_payload(item)
    assert json.loads(json.dumps(payload)) == payload
    assert payload["subjects"] == list(item.keys)
    assert {r["reason"] for r in payload["rejections"]} == {"ambiguous_candidates"}
    # The candidates live in rejections, not repeated inside every finding.
    assert all("candidates" not in f for f in payload["findings"])
