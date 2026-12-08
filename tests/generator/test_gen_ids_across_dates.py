"""Record ids must be unique across business dates, not just within one day.

Ingest upserts by natural key, so two days that reuse an id would silently
overwrite one another.
"""

import csv
from pathlib import Path

import gen_synthetic as gen
import pytest
from typer.testing import CliRunner

CONFIG = Path(__file__).resolve().parents[2] / "config"
ID_COLUMNS = {
    "ledger.csv": "entry_id",
    "gateway_txn.csv": "payment_id",
    "gateway_payout.csv": "utr",
    "bank.csv": "stmt_ref",
}


def ids(out: Path, business_date: str) -> dict[str, set[str]]:
    args = [
        "--date", business_date, "--out", str(out), "--txns", "200", "--seed", "5",
        "--difficulty", "easy", "--config-dir", str(CONFIG),
    ]  # fmt: skip
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    found = {}
    for name, column in ID_COLUMNS.items():
        with (out / name).open(newline="", encoding="utf-8") as handle:
            found[name] = {row[column] for row in csv.DictReader(handle)}
    return found


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("2026-12-01", "2026-12-02"),
        ("2026-12-04", "2026-12-05"),  # Friday and Saturday share a bank credit date
    ],
)
def test_the_same_seed_on_two_dates_shares_no_ids(tmp_path: Path, first: str, second: str) -> None:
    a = ids(tmp_path / "a", first)
    b = ids(tmp_path / "b", second)
    for name in ID_COLUMNS:
        assert a[name] & b[name] == set(), name
