"""Mapping validation and per-row normalisation, including a second bank format."""

from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from recon.adapters.mapping import MappingError, SourceMapping, load_currencies, load_mapping
from recon.canonical.normalize import RowError, normalise

CONFIG = Path(__file__).resolve().parents[2] / "config"
CURRENCIES = load_currencies(CONFIG / "currencies.yaml")


def document(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(
        (CONFIG / "mappings" / f"{name}.yaml").read_text(encoding="utf-8")
    )
    return loaded


def field(doc: dict[str, Any], target: str) -> dict[str, Any]:
    found: dict[str, Any] = next(f for f in doc["fields"] if f["target"] == target)
    return found


def write(tmp_path: Path, doc: dict[str, Any]) -> Path:
    path = tmp_path / "mapping.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


# --- mapping validation ------------------------------------------------------


@pytest.mark.parametrize("name", ["ledger", "gateway_txn", "gateway_payout", "bank_hdfc"])
def test_the_committed_mappings_load(name: str) -> None:
    assert load_mapping(CONFIG / "mappings" / f"{name}.yaml").source_system


def test_a_required_field_left_unmapped_is_named(tmp_path: Path) -> None:
    doc = document("ledger")
    doc["fields"].remove(field(doc, "amount_minor"))
    with pytest.raises(MappingError, match="amount_minor"):
        load_mapping(write(tmp_path, doc))


@pytest.mark.parametrize(
    ("target", "change", "match"),
    [
        ("amount_minor", {"required": False}, "amount_minor"),
        ("amount_minor", {"type": "string", "currency_field": None}, "needs type money"),
        ("amount_minor", {"currency_field": "narration"}, "currency_field"),
        ("occurred_at", {"tz_column": None}, "tz or tz_column"),
        ("occurred_at", {"format": "%d/%m/%Y"}, "time of day"),
        ("booked_rate_bps", {"scale": None}, "scale"),
        ("booked_rate_bps", {"scale": 3}, "power of ten"),
        ("order_ref", {"colour": "red"}, "colour"),
        ("order_ref", {"constant": "x"}, "exactly one"),
        ("order_ref", {"target": "nonsense"}, "nonsense"),
    ],
)
def test_bad_mappings_are_refused(
    tmp_path: Path, target: str, change: dict[str, Any], match: str
) -> None:
    doc = document("ledger")
    spec = field(doc, target)
    spec.update(change)
    for key in [k for k, v in spec.items() if v is None]:
        del spec[key]
    with pytest.raises(MappingError, match=match):
        load_mapping(write(tmp_path, doc))


# --- normalisation -----------------------------------------------------------

LEDGER_ROW = {
    "entry_id": "  LE_0001 ",
    "order_id": "Order_AB",
    "payment_ref": "PAY_Xy",
    "amount": "1,000.00",
    "currency": "inr",
    "instrument": "Card",
    "scope": "DOMESTIC",
    "event_type": "capture",
    "occurred_at_local": "2026-12-01 23:52:00",
    "tz": "Asia/Kolkata",
    "booked_rate": "",
}


def ledger_mapping() -> SourceMapping:
    return load_mapping(CONFIG / "mappings" / "ledger.yaml")


def test_ids_are_trimmed_and_case_folded_with_the_raw_value_kept() -> None:
    row = normalise(LEDGER_ROW, ledger_mapping(), CURRENCIES)
    assert row.natural_key == "ledger:internal:le_0001"
    assert row.fields["external_id"] == "le_0001"
    assert row.fields["gateway_ref"] == "pay_xy"
    assert row.fields["currency"] == "INR"
    assert row.fields["instrument"] == "card"
    assert row.fields["amount_minor"] == 100_000
    assert row.fields["booked_rate_bps"] is None
    assert row.raw["entry_id"] == "  LE_0001 "


def test_known_prefixes_are_stripped_when_declared() -> None:
    doc = document("ledger")
    field(doc, "gateway_ref")["strip_prefixes"] = ["pay_"]
    row = normalise(LEDGER_ROW, SourceMapping.model_validate(doc), CURRENCIES)
    assert row.fields["gateway_ref"] == "xy"


@pytest.mark.parametrize(
    ("column", "value", "match"),
    [
        ("amount", "", "amount_minor: required"),
        ("amount", "1.234", "decimal"),
        ("amount", "99999999999999999999", "does not fit"),
        ("currency", "XYZ", "unknown currency"),
        ("event_type", "payment", "not one of"),
        ("tz", "Mars/Base", "zone"),
        ("entry_id", "   ", "external_id"),
    ],
)
def test_bad_values_name_the_field(column: str, value: str, match: str) -> None:
    with pytest.raises(RowError, match=match):
        normalise({**LEDGER_ROW, column: value}, ledger_mapping(), CURRENCIES)


# --- a different bank format is only a different mapping -----------------------

OTHER_BANK = {
    "source_type": "bank",
    "source_system": "icici",
    "natural_key": ["Statement", "Serial"],
    "fields": [
        {"target": "statement_ref", "column": "Statement", "type": "id", "required": True},
        {"target": "utr", "column": "Ref No", "type": "id"},
        {"target": "currency", "constant": "INR", "type": "currency", "required": True},
        {
            "target": "amount_minor", "column": "Amount", "type": "money",
            "currency_field": "currency", "required": True,
        },
        {"target": "narration", "column": "Particulars", "type": "string"},
        {
            "target": "value_date", "column": "Value Dt", "type": "date",
            "format": "%d/%m/%y", "required": True,
        },
    ],
}  # fmt: skip
OTHER_ROW = {
    "Statement": "ST9",
    "Serial": "0003",
    "Ref No": "UTR_ABC",
    "Amount": "3,94,221.40",
    "Particulars": "NEFT",
    "Value Dt": "03/12/26",
}


def test_another_bank_layout_needs_no_code() -> None:
    row = normalise(OTHER_ROW, SourceMapping.model_validate(OTHER_BANK), CURRENCIES)
    assert row.natural_key == "bank:icici:st9:0003"
    assert row.fields["amount_minor"] == 39_422_140
    assert row.fields["value_date"] == date(2026, 12, 3)


# --- sign convention. These two depend on money.as_outflow / from_debit_credit ----


def test_an_outflow_rule_signs_refunds_negative() -> None:
    doc = document("ledger")
    field(doc, "amount_minor")["outflow_when"] = {"column": "event_type", "values": ["refund"]}
    mapping = SourceMapping.model_validate(doc)
    for amount in ("250.00", "-250.00"):  # whichever sign the export uses
        values = {**LEDGER_ROW, "event_type": "REFUND", "amount": amount}
        row = normalise(values, mapping, CURRENCIES)
        assert row.fields["amount_minor"] == -25_000
    row = normalise({**LEDGER_ROW, "amount": "250.00"}, mapping, CURRENCIES)
    assert row.fields["amount_minor"] == 25_000


@pytest.mark.parametrize(
    ("debit", "credit", "expected"), [("", "976.40", 97_640), ("17.70", "0.00", -1_770)]
)
def test_withdrawal_and_deposit_columns(debit: str, credit: str, expected: int) -> None:
    doc = {**OTHER_BANK, "fields": [dict(f) for f in OTHER_BANK["fields"]]}
    amount = field(doc, "amount_minor")
    del amount["column"]
    amount["debit_credit"] = {"debit": "Withdrawal", "credit": "Deposit"}
    row = normalise(
        {**OTHER_ROW, "Withdrawal": debit, "Deposit": credit},
        SourceMapping.model_validate(doc),
        CURRENCIES,
    )
    assert row.fields["amount_minor"] == expected
