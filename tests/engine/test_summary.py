"""The run summary: counts per stage, totals, and ledger match rates by count and value."""

from engine_factories import RULES, bank, gateway, ledger, payout

from recon.engine.cascade import run_cascade
from recon.engine.model import Leg, Stage
from recon.engine.records import Records
from recon.engine.summary import MatchSummary, StageCount, ValueTotal, summarise

RECORDS = Records(
    ledger=(
        ledger("le_1", 100_000, ref="pay_1"),  # exact
        ledger("le_2", 300_000),  # tolerance, no id
        ledger("le_3", 50_000, ref="pay_3"),  # refused: gross differs
        ledger("le_4", -20_000, ref="rfnd_4", event="refund"),  # refused: no expectation
        ledger("le_5", 3_000, currency="USD", ref="pay_5"),  # no counterpart
    ),
    gateway=(
        gateway("pay_1", 100_000),
        gateway("pay_2", 300_000),
        gateway("pay_3", 50_001),
        gateway("rfnd_4", -20_000, fee=0, tax=0, event="refund"),
    ),
    payouts=(payout("utr_1", 5_000_000), payout("utr_2", 7_000_000)),
    bank=(bank("s_1", 5_000_000, utr="utr_1"),),
)


def summary() -> MatchSummary:
    return summarise(RECORDS, run_cascade(RECORDS, RULES))


def test_every_leg_and_stage_is_listed_in_cascade_order_even_when_empty() -> None:
    assert summary().stages == (
        StageCount(Leg.LEDGER_GATEWAY, Stage.EXACT, groups=1, records=2),
        StageCount(Leg.LEDGER_GATEWAY, Stage.TOLERANCE, groups=1, records=2),
        StageCount(Leg.PAYOUT_BANK, Stage.EXACT, groups=1, records=2),
        StageCount(Leg.PAYOUT_BANK, Stage.TOLERANCE, groups=0, records=0),
        StageCount(Leg.PAYOUT_BANK, Stage.GROUPING, groups=0, records=0),
        StageCount(Leg.GATEWAY_PAYOUT, Stage.GROUPING, groups=0, records=0),
    )


def test_totals_count_records_from_every_source() -> None:
    result = summary()
    assert result.records == 12
    assert result.records_matched == 6
    assert result.records_unmatched == 6


def test_the_rate_by_count_is_over_ledger_rows() -> None:
    result = summary()
    assert (result.ledger_rows, result.ledger_matched) == (5, 2)
    assert result.rate_by_count_bps == 4_000


def test_the_rate_by_value_is_per_currency_over_absolute_ledger_amounts() -> None:
    # A refund is money at stake too, so its size counts whatever its sign.
    result = summary()
    assert result.ledger_value == (
        ValueTotal("INR", total_minor=470_000, matched_minor=400_000),
        ValueTotal("USD", total_minor=3_000, matched_minor=0),
    )
    assert [v.rate_bps for v in result.ledger_value] == [8_510, 0]


def test_an_empty_day_has_no_rate_rather_than_a_division_by_zero() -> None:
    empty = summarise(Records(), run_cascade(Records(), RULES))
    assert empty.records == empty.records_matched == 0
    assert empty.rate_by_count_bps is None
    assert empty.ledger_value == ()


def test_it_survives_a_round_trip_through_json() -> None:
    result = summary()
    assert MatchSummary.from_json(result.to_json()) == result
