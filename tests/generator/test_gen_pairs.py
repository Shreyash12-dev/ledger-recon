"""labels.json names the records that truly belong together, so a match can be confirmed.

Anomalies say what is wrong; ``pairs`` says what is right. Without it a test
could only check that the engine's matches are not anomalies, not that they
pair the right records.
"""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path
from typing import Any

import gen_synthetic as gen
import pytest
from typer.testing import CliRunner

CONFIG = Path(__file__).resolve().parents[2] / "config"


def generate(out: Path, difficulty: str) -> dict[str, Any]:
    args = [
        "--date", date(2026, 12, 1).isoformat(), "--out", str(out), "--txns", "400",
        "--seed", "5", "--difficulty", difficulty, "--config-dir", str(CONFIG),
    ]  # fmt: skip
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    labels: dict[str, Any] = json.loads((out / "labels.json").read_text(encoding="utf-8"))
    return labels


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


@pytest.fixture(scope="module", params=["easy", "normal", "hard"])
def day(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp(request.param)
    generate(out, request.param)
    return out


def labels_of(day: Path) -> dict[str, Any]:
    result: dict[str, Any] = json.loads((day / "labels.json").read_text(encoding="utf-8"))
    return result


def test_pairs_are_listed_by_leg_with_two_keys_each(day: Path) -> None:
    pairs = labels_of(day)["pairs"]
    assert pairs
    assert {p["leg"] for p in pairs} == {"ledger_gateway", "payout_bank"}
    assert all(len(p["keys"]) == 2 and p["keys"] == sorted(p["keys"]) for p in pairs)
    assert pairs == sorted(pairs, key=lambda p: (p["leg"], p["keys"]))


def test_every_paired_key_is_in_the_files(day: Path) -> None:
    present = {f"ledger:internal:{r['entry_id']}" for r in rows(day / "ledger.csv")}
    present |= {f"gw:razorpay:{r['payment_id']}" for r in rows(day / "gateway_txn.csv")}
    present |= {f"payout:razorpay:{r['utr']}" for r in rows(day / "gateway_payout.csv")}
    present |= {f"bank:hdfc:{r['stmt_ref']}" for r in rows(day / "bank.csv")}
    assert {k for p in labels_of(day)["pairs"] for k in p["keys"]} <= present


def test_no_record_is_in_two_pairs(day: Path) -> None:
    keys = [k for p in labels_of(day)["pairs"] for k in p["keys"]]
    assert len(keys) == len(set(keys))


def test_each_pair_joins_one_side_to_the_other(day: Path) -> None:
    for pair in labels_of(day)["pairs"]:
        prefixes = sorted(k.split(":")[0] for k in pair["keys"])
        expected = ["gw", "ledger"] if pair["leg"] == "ledger_gateway" else ["bank", "payout"]
        assert prefixes == expected


def test_every_ledger_row_but_a_duplicate_is_paired(day: Path) -> None:
    labels = labels_of(day)
    paired = {k for p in labels["pairs"] for k in p["keys"]}
    ledger = {f"ledger:internal:{r['entry_id']}" for r in rows(day / "ledger.csv")}
    duplicates = [a for a in labels["anomalies"] if a["cause"] == "DUPLICATE"]
    # One of each duplicated pair is the copy: it has no counterpart of its own.
    assert len(ledger - paired) == len(duplicates)


def test_every_credited_payout_is_paired_and_no_waiting_one_is(day: Path) -> None:
    labels = labels_of(day)
    paired = {k for p in labels["pairs"] for k in p["keys"]}
    payouts = {f"payout:razorpay:{r['utr']}" for r in rows(day / "gateway_payout.csv")}
    waiting = {k for a in labels["anomalies"] if a["cause"] == "TIMING_BANK" for k in a["subjects"]}
    assert payouts - paired == waiting


def test_pairs_are_deterministic(tmp_path: Path) -> None:
    assert generate(tmp_path / "a", "hard") == generate(tmp_path / "b", "hard")
