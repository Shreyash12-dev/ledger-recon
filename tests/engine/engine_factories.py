"""Records and rules for engine tests.

Fee and tax default to what the real rule file expects, so a test states only
the field it is about.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from recon.engine.records import BankRecord, GatewayRecord, LedgerRecord, PayoutRecord
from recon.money import net_of
from recon.rules.fees import expected_settlement
from recon.rules.loader import load_rule_set
from recon.rules.schema import RuleSet

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config"
RULES = load_rule_set(CONFIG / "gateways" / "razorpay.yaml", CONFIG)

# Midday in Asia/Kolkata on 1 December 2026, well clear of any date boundary.
NOON = datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
CREDIT_DAY = date(2026, 12, 3)


def at_day(offset: int) -> datetime:
    return NOON + timedelta(days=offset)


def ledger(  # noqa: PLR0913 -- one keyword per field a test may want to vary
    entry: str,
    amount: int,
    *,
    ref: str | None = None,
    currency: str = "INR",
    event: str = "capture",
    at: datetime = NOON,
    rate: int | None = None,
    instrument: str = "upi",
    scope: str = "domestic",
    order: str | None = None,
) -> LedgerRecord:
    return LedgerRecord(
        natural_key=f"ledger:internal:{entry}",
        gateway_ref=ref,
        amount_minor=amount,
        currency=currency,
        event_type=event,
        occurred_at=at,
        booked_rate_bps=rate,
        instrument=instrument,
        scope=scope,
        order_ref=order,
    )


def gateway(  # noqa: PLR0913 -- one keyword per field a test may want to vary
    payment: str,
    gross: int,
    *,
    fee: int | None = None,
    tax: int | None = None,
    net: int | None = None,
    currency: str = "INR",
    settle_currency: str = "INR",
    event: str = "capture",
    at: datetime = NOON,
    instrument: str = "upi",
    scope: str = "domestic",
    rate: int | None = None,
    payout_ref: str | None = None,
    order: str | None = None,
) -> GatewayRecord:
    if fee is None or tax is None:
        expected = expected_settlement(gross, instrument, scope, RULES)
        fee = expected.fee if fee is None else fee
        tax = expected.tax if tax is None else tax
    return GatewayRecord(
        natural_key=f"gw:razorpay:{payment}",
        payment_id=payment,
        gross_minor=gross,
        fee_minor=fee,
        tax_minor=tax,
        net_minor=net_of(gross, fee, tax) if net is None else net,
        currency=currency,
        settle_currency=settle_currency,
        event_type=event,
        captured_at=at,
        instrument=instrument,
        scope=scope,
        conv_rate_bps=rate,
        payout_ref=payout_ref,
        order_ref=order,
    )


def payout(  # noqa: PLR0913 -- one keyword per field a test may want to vary
    utr: str,
    gross: int,
    *,
    fee: int = 0,
    tax: int = 0,
    adjustment: int = 0,
    net: int | None = None,
    currency: str = "INR",
    credit_day: date | None = CREDIT_DAY,
) -> PayoutRecord:
    return PayoutRecord(
        natural_key=f"payout:razorpay:{utr}",
        payout_ref=utr,
        gross_minor=gross,
        fee_minor=fee,
        tax_minor=tax,
        adjustment_minor=adjustment,
        net_minor=net_of(gross, fee, tax, -adjustment) if net is None else net,
        currency=currency,
        initiated_at=datetime(2026, 12, 3, 4, 30, tzinfo=UTC),
        expected_credit_date=credit_day,
    )


def bank(
    stmt: str,
    amount: int,
    *,
    utr: str | None = None,
    currency: str = "INR",
    value_date: date = CREDIT_DAY,
) -> BankRecord:
    return BankRecord(
        natural_key=f"bank:hdfc:{stmt}",
        utr=utr,
        amount_minor=amount,
        currency=currency,
        value_date=value_date,
    )


def with_grouping(
    rules: RuleSet = RULES,
    *,
    per_member: int | None = None,
    total: int | None = None,
    max_members: int | None = None,
) -> RuleSet:
    """The rule set with some grouping tolerances replaced."""
    tolerances = rules.tolerances
    grouping = tolerances.grouping.model_copy(
        update={
            k: v
            for k, v in (
                ("residual_minor_per_member", per_member),
                ("residual_minor_total", total),
                ("max_members", max_members),
            )
            if v is not None
        }
    )
    return rules.model_copy(
        update={"tolerances": tolerances.model_copy(update={"grouping": grouping})}
    )


def with_tolerances(
    rules: RuleSet = RULES,
    *,
    exact_minor: int | None = None,
    floor_minor: int | None = None,
    bps: int | None = None,
    days: int | None = None,
) -> RuleSet:
    """The rule set with some tolerances replaced."""
    tolerances = rules.tolerances
    amount_date = tolerances.amount_date.model_copy(
        update={
            k: v
            for k, v in (("amount_minor", floor_minor), ("amount_bps", bps), ("date_days", days))
            if v is not None
        }
    )
    exact = tolerances.exact_id
    if exact_minor is not None:
        exact = exact.model_copy(update={"amount_minor": exact_minor})
    return rules.model_copy(
        update={
            "tolerances": tolerances.model_copy(
                update={"amount_date": amount_date, "exact_id": exact}
            )
        }
    )
