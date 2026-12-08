"""The cascade: stages in order per leg, each seeing only what the earlier ones left."""

from engine_factories import RULES, bank, gateway, ledger, payout

from recon.engine.cascade import run_cascade
from recon.engine.model import Leg, Stage
from recon.engine.records import Records


def test_the_tolerance_stage_cannot_take_what_the_exact_stage_matched() -> None:
    # pay_1 belongs to le_1 by id. le_2 has no id and the same amount: if the
    # tolerance stage saw pay_1 it would match it to le_2 as well.
    records = Records(
        ledger=(ledger("le_1", 100_000, ref="pay_1"), ledger("le_2", 100_000)),
        gateway=(gateway("pay_1", 100_000),),
    )
    result = run_cascade(records, RULES)
    (group,) = result.groups
    assert group.stage is Stage.EXACT
    assert result.evidence == ()
    assert result.unmatched == frozenset({"ledger:internal:le_2"})


def test_both_legs_run() -> None:
    records = Records(
        ledger=(ledger("le_1", 100_000, ref="pay_1"),),
        gateway=(gateway("pay_1", 100_000),),
        payouts=(payout("utr_1", 5_000_000),),
        bank=(bank("s_1", 5_000_000, utr="utr_1"),),
    )
    result = run_cascade(records, RULES)
    assert sorted(g.leg for g in result.groups) == [Leg.LEDGER_GATEWAY, Leg.PAYOUT_BANK]
    assert result.unmatched == frozenset()


def test_a_record_is_in_at_most_one_group() -> None:
    records = Records(
        ledger=(
            ledger("le_1", 100_000, ref="pay_1"),
            ledger("le_2", 200_000),
            ledger("le_3", 300_000, ref="pay_missing"),
        ),
        gateway=(gateway("pay_1", 100_000), gateway("pay_2", 200_000), gateway("pay_3", 300_000)),
    )
    result = run_cascade(records, RULES)
    principals = [
        m.natural_key for g in result.groups for m in g.members if m.role.value == "principal"
    ]
    assert len(principals) == len(set(principals)) == 6
    assert [g.stage for g in result.groups] == [Stage.EXACT, Stage.TOLERANCE, Stage.TOLERANCE]


def test_records_rejected_by_identifier_stay_unmatched() -> None:
    records = Records(
        ledger=(ledger("le_1", 100_001, ref="pay_1"),),
        gateway=(gateway("pay_1", 100_000),),
    )
    result = run_cascade(records, RULES)
    assert result.groups == ()
    assert result.unmatched == frozenset({"ledger:internal:le_1", "gw:razorpay:pay_1"})
    assert result.evidence


def test_an_empty_day_is_not_an_error() -> None:
    result = run_cascade(Records(), RULES)
    assert result.groups == ()
    assert result.unmatched == frozenset()
