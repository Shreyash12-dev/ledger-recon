"""Turn one string record into canonical fields.

Amounts become signed minor units through ``recon.money``, timestamps become UTC
through ``recon.clock``, ids are trimmed and case-folded, and the source row is
kept untouched in ``raw``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from recon.adapters.mapping import FieldSpec, SourceMapping
from recon.clock import format_local, parse_date, parse_local, to_utc
from recon.money import as_outflow, from_debit_credit, parse_amount

# The first part of a natural key, by source type (see DESIGN.md, data model).
KEY_PREFIX = {"ledger": "ledger", "gateway_txn": "gw", "gateway_payout": "payout", "bank": "bank"}

# Postgres bigint and integer ranges.
BIGINT = range(-(2**63), 2**63)
INT = range(-(2**31), 2**31)
_INTEGER = re.compile(r"[+-]?[0-9]+")


class RowError(ValueError):
    """This row cannot be canonicalised; the message says which field and why."""


@dataclass(frozen=True)
class CanonicalRow:
    natural_key: str
    fields: dict[str, object]  # one entry per mapped target; None when empty
    raw: dict[str, object]


def normalise_id(text: str, strip_prefixes: tuple[str, ...] = ()) -> str:
    """Trim, case-fold, and drop the first matching known prefix (FR-10)."""
    value = text.strip().casefold()
    for prefix in strip_prefixes:
        if value.startswith(prefix.casefold()):
            return value[len(prefix.casefold()) :]
    return value


def _within(value: int, bounds: range) -> int:
    if value not in bounds:
        raise ValueError(f"{value} does not fit the column")
    return value


def _money(spec: FieldSpec, values: Mapping[str, str], scale: int) -> int | None:
    if spec.debit_credit:
        debit = values.get(spec.debit_credit.debit, "").strip()
        credit = values.get(spec.debit_credit.credit, "").strip()
        if not debit and not credit:
            return None
        return from_debit_credit(
            parse_amount(debit, scale) if debit else None,
            parse_amount(credit, scale) if credit else None,
        )
    text = _text(spec, values)
    if not text:
        return None
    amount = parse_amount(text, scale)
    rule = spec.outflow_when
    if rule and values.get(rule.column, "").strip().casefold() in {
        v.casefold() for v in rule.values
    }:
        return as_outflow(amount)
    return amount


def _text(spec: FieldSpec, values: Mapping[str, str]) -> str:
    if spec.constant is not None:
        return spec.constant.strip()
    return values.get(spec.column or "", "").strip()


def _zone(spec: FieldSpec, values: Mapping[str, str]) -> str:
    zone = spec.tz if spec.tz is not None else values.get(spec.tz_column or "", "").strip()
    if not zone:
        raise ValueError(f"no time zone in column {spec.tz_column!r}")
    return zone


def _convert(  # noqa: PLR0911, PLR0912 -- one branch and return per field type
    spec: FieldSpec,
    values: Mapping[str, str],
    converted: Mapping[str, object],
    currencies: Mapping[str, int],
) -> object:
    """The canonical value of one field, or None when the source is empty."""
    if spec.type == "money":
        currency = str(converted[spec.currency_field or ""])
        amount = _money(spec, values, currencies[currency])
        return None if amount is None else _within(amount, BIGINT)

    text = _text(spec, values)
    if not text:
        return None
    match spec.type:
        case "id":
            return normalise_id(text, spec.strip_prefixes) or None
        case "string":
            return text
        case "enum":
            value = text.casefold()
            if value not in (spec.allowed or ()):
                raise ValueError(f"{text!r} is not one of {', '.join(spec.allowed or ())}")
            return value
        case "currency":
            code = text.upper()
            if code not in currencies:
                raise ValueError(f"unknown currency {text!r}")
            return code
        case "scaled":
            return _within(parse_amount(text, spec.scale or 0), BIGINT)
        case "integer":
            if not _INTEGER.fullmatch(text):
                raise ValueError(f"not a whole number: {text!r}")
            return _within(int(text), INT)
        case "timestamp":
            zone = _zone(spec, values)
            local = format_local(parse_local(text, spec.format)) if spec.format else text
            return to_utc(local, zone)
        case "date":
            return parse_date(text, spec.format)


def normalise(
    values: Mapping[str, str], mapping: SourceMapping, currencies: Mapping[str, int]
) -> CanonicalRow:
    """Canonicalise one record. Raises ``RowError`` naming the first bad field."""
    converted: dict[str, object] = {}
    source_zones: dict[str, str] = {}
    # Currencies first: money fields need them to know their scale.
    ordered = sorted(mapping.fields, key=lambda spec: spec.type != "currency")
    for spec in ordered:
        try:
            value = _convert(spec, values, converted, currencies)
        except ValueError as exc:
            raise RowError(f"{spec.target}: {exc}") from exc
        if value is None and spec.required:
            raise RowError(f"{spec.target}: required value is empty")
        converted[spec.target] = value
        if spec.type == "timestamp" and spec.tz is not None and value is not None:
            source_zones[spec.target] = spec.tz

    parts = [normalise_id(values.get(column, "")) for column in mapping.natural_key]
    if not all(parts):
        raise RowError(f"natural key column(s) {', '.join(mapping.natural_key)} are empty")
    natural_key = ":".join([KEY_PREFIX[mapping.source_type], mapping.source_system, *parts])

    raw: dict[str, object] = dict(values)
    if source_zones:
        # FR-8 keeps the source zone. A zone that came from the mapping rather
        # than from a column is not in the row, so it is recorded alongside.
        raw["_source_tz"] = source_zones
    return CanonicalRow(natural_key, converted, raw)
