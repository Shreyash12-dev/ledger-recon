"""expected_settlement: worked examples, variants, and agreement with the generator."""

import csv
from collections.abc import Callable
from pathlib import Path
from typing import Any

import gen_synthetic as gen
import pytest
from hypothesis import given
from hypothesis import strategies as st
from typer.testing import CliRunner

from recon.money import RoundMode, parse_amount
from recon.rules.fees import Settlement, SettlementError, expected_settlement
from recon.rules.loader import NoFeeRuleError, load_rule_set
from recon.rules.schema import RuleSet, TaxBase

CONFIG = Path(__file__).resolve().parents[2] / "config"
RULES = load_rule_set(CONFIG / "gateways" / "razorpay.yaml", CONFIG)
SCALE = RULES.rule_set.minor_unit_scale
TXNS = 10_000


def with_fees(change: Callable[[dict[str, Any]], object]) -> RuleSet:
    """The committed rules with ``change`` applied to every fee rule."""
    data = RULES.model_dump(exclude_none=True)
    for fee in data["fees"]:
        change(fee)
    return RuleSet.model_validate(data)


GROSS_BASE = with_fees(lambda fee: fee["tax"].update(base="gross"))


# --- worked examples -------------------------------------------------------------


@pytest.mark.parametrize(
    ("gross", "instrument", "scope", "fee", "tax", "net", "fee_bps"),
    [
        (100_000, "card", "domestic", 2_000, 360, 97_640, 200),  # DESIGN.md
        (34_950, "upi", "domestic", 699, 126, 34_125, 200),  # DESIGN.md rounding
        (1_060_800, "card", "international", 37_128, 6_683, 1_016_989, 350),  # DESIGN.md FX
        (0, "upi", "domestic", 0, 0, 0, 200),
        (1, "netbanking", "domestic", 0, 0, 1, 200),
    ],
)
def test_worked_examples(  # noqa: PLR0913, PLR0917 -- one parameter per column
    gross: int, instrument: str, scope: str, fee: int, tax: int, net: int, fee_bps: int
) -> None:
    assert expected_settlement(gross, instrument, scope, RULES) == Settlement(
        gross=gross,
        fee=fee,
        tax=tax,
        net=net,
        fee_bps_used=fee_bps,
        tax_bps_used=1_800,
        tax_base=TaxBase.FEE,
        rounding_mode=RoundMode.HALF_UP,
    )


def test_tax_on_gross_instead_of_fee_is_a_very_different_answer() -> None:
    on_fee = expected_settlement(100_000, "card", "domestic", RULES)
    on_gross = expected_settlement(100_000, "card", "domestic", GROSS_BASE)
    assert (on_fee.tax, on_fee.net) == (360, 97_640)
    assert (on_gross.tax, on_gross.net) == (18_000, 80_000)
    assert on_gross.tax_base is TaxBase.GROSS


def test_a_fixed_fee_is_added_and_taxed() -> None:
    rules = with_fees(lambda fee: fee.update(fixed_minor=300))
    result = expected_settlement(100_000, "card", "domestic", rules)
    assert (result.fee, result.tax, result.net) == (2_300, 414, 97_286)


def test_the_rounding_unit_applies_to_fee_and_tax() -> None:
    rules = with_fees(lambda fee: fee["rounding"].update(unit_minor=100))
    result = expected_settlement(34_950, "upi", "domestic", rules)
    assert (result.fee, result.tax, result.net) == (700, 100, 34_150)


def test_the_rounding_mode_comes_from_the_rule() -> None:
    rules = with_fees(lambda fee: fee["rounding"].update(mode="floor"))
    result = expected_settlement(34_950, "upi", "domestic", rules)
    assert (result.tax, result.rounding_mode) == (125, RoundMode.FLOOR)


@given(st.integers(min_value=0, max_value=10**12))
def test_the_decomposition_always_adds_up(gross: int) -> None:
    for rules in (RULES, GROSS_BASE):
        result = expected_settlement(gross, "card", "domestic", rules)
        assert result.gross == gross
        assert result.net == gross - result.fee - result.tax
        assert result.fee >= 0
        assert result.tax >= 0


# --- refusals --------------------------------------------------------------------


def test_per_payout_rounding_has_no_per_transaction_figure() -> None:
    rules = with_fees(lambda fee: fee["rounding"].update(applied_at="per_payout"))
    with pytest.raises(SettlementError, match="per_payout"):
        expected_settlement(100_000, "card", "domestic", rules)


def test_a_negative_gross_is_refused() -> None:
    with pytest.raises(SettlementError, match="negative"):
        expected_settlement(-100_000, "card", "domestic", RULES)


def test_an_uncovered_transaction_is_refused() -> None:
    with pytest.raises(NoFeeRuleError):
        expected_settlement(100_000, "upi", "international", RULES)


# --- agreement with the generator --------------------------------------------------


@pytest.fixture(scope="module")
def rows(tmp_path_factory: pytest.TempPathFactory) -> list[dict[str, str]]:
    """10,000 gateway captures with no anomaly injected: every line should be exact."""
    out = tmp_path_factory.mktemp("clean_day")
    args = [
        "--date", "2026-12-01", "--out", str(out), "--txns", str(TXNS), "--seed", "23",
        "--config-dir", str(CONFIG),
    ]  # fmt: skip
    for cause in gen.CAUSES:
        args += ["--cause", f"{cause}=0"]
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    with (out / "gateway_txn.csv").open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def amounts(row: dict[str, str]) -> tuple[int, int, int, int]:
    gross, fee, tax, net = (parse_amount(row[c], SCALE) for c in ("gross", "fee", "tax", "net"))
    return gross, fee, tax, net


def test_the_clean_day_is_what_it_claims(rows: list[dict[str, str]]) -> None:
    assert len(rows) == TXNS
    assert {row["event_type"] for row in rows} == {"capture"}
    assert {row["instrument"] for row in rows} == {"card", "upi", "netbanking"}
    assert {row["scope"] for row in rows} == {"domestic", "international"}


def test_every_generated_row_matches_to_the_minor_unit(rows: list[dict[str, str]]) -> None:
    wrong = []
    for row in rows:
        gross, fee, tax, net = amounts(row)
        expected = expected_settlement(gross, row["instrument"], row["scope"], RULES)
        if (expected.fee, expected.tax, expected.net) != (fee, tax, net):
            wrong.append((row["payment_id"], expected, fee, tax, net))
    assert wrong == []


def test_taxing_gross_matches_no_generated_row(rows: list[dict[str, str]]) -> None:
    agreeing = [
        row["payment_id"]
        for row in rows
        if expected_settlement(amounts(row)[0], row["instrument"], row["scope"], GROSS_BASE).net
        == amounts(row)[3]
    ]
    assert agreeing == []
