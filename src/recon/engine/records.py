"""Canonical records as the engine sees them: plain frozen values, keyed by natural key.

There is no database id here. Identity is the natural key; whoever persists a
result maps keys back to rows.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any


@dataclass(frozen=True)
class LedgerRecord:
    natural_key: str
    gateway_ref: str | None
    amount_minor: int  # in ``currency``; signed, money in is positive
    currency: str
    event_type: str
    occurred_at: datetime  # UTC
    booked_rate_bps: int | None = None  # FX rows: settlement units per card unit, x10,000
    instrument: str | None = None
    scope: str | None = None
    order_ref: str | None = None  # the order this row books, shared with its gateway line


@dataclass(frozen=True)
class GatewayRecord:
    natural_key: str
    payment_id: str
    gross_minor: int  # gross, fee, tax and net are in ``settle_currency``
    fee_minor: int
    tax_minor: int
    net_minor: int
    currency: str  # the currency the customer paid in
    settle_currency: str
    event_type: str
    captured_at: datetime
    instrument: str | None = None
    scope: str | None = None
    conv_rate_bps: int | None = None
    payout_ref: str | None = None
    order_ref: str | None = None


@dataclass(frozen=True)
class PayoutRecord:
    natural_key: str
    payout_ref: str
    gross_minor: int
    fee_minor: int
    tax_minor: int
    adjustment_minor: int
    net_minor: int
    currency: str
    initiated_at: datetime
    expected_credit_date: date | None = None


@dataclass(frozen=True)
class BankRecord:
    natural_key: str
    utr: str | None
    amount_minor: int
    currency: str
    value_date: date


@dataclass(frozen=True)
class Records:
    """One run's input. Order is irrelevant: every stage sorts by natural key."""

    ledger: tuple[LedgerRecord, ...] = ()
    gateway: tuple[GatewayRecord, ...] = ()
    payouts: tuple[PayoutRecord, ...] = ()
    bank: tuple[BankRecord, ...] = ()


AnyRecord = LedgerRecord | GatewayRecord | PayoutRecord | BankRecord

RECORD_TYPES: Mapping[str, type[AnyRecord]] = {
    "ledger": LedgerRecord,
    "gateway_txn": GatewayRecord,
    "gateway_payout": PayoutRecord,
    "bank": BankRecord,
}


def record_from_fields(
    source_type: str, natural_key: str, fields: Mapping[str, object]
) -> AnyRecord:
    """Build an engine record from canonical fields, as ingest or the database holds them.

    Fields the engine does not use are ignored. A missing field the record needs
    raises ``KeyError``.
    """
    cls = RECORD_TYPES[source_type]
    values: dict[str, Any] = {"natural_key": natural_key}
    for spec in dataclasses.fields(cls):
        if spec.name == "natural_key":
            continue
        if spec.name in fields:
            values[spec.name] = fields[spec.name]
        elif spec.default is dataclasses.MISSING:
            raise KeyError(f"{source_type} record {natural_key} has no {spec.name}")
    return cls(**values)
