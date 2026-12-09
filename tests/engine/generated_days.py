"""Generated days, read and canonicalised exactly as ingest does, without a database."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import gen_synthetic as gen
from engine_factories import CONFIG
from typer.testing import CliRunner

from recon.adapters.csv_source import read_csv
from recon.adapters.mapping import load_currencies, load_mapping
from recon.canonical.normalize import normalise
from recon.engine.records import Records, record_from_fields

DAY = date(2026, 12, 1)
CURRENCIES = load_currencies(CONFIG / "currencies.yaml")
SOURCES = {
    "ledger": ("ledger.csv", "ledger.yaml"),
    "gateway_txn": ("gateway_txn.csv", "gateway_txn.yaml"),
    "gateway_payout": ("gateway_payout.csv", "gateway_payout.yaml"),
    "bank": ("bank.csv", "bank_hdfc.yaml"),
}


@dataclass(frozen=True)
class GeneratedDay:
    records: Records
    labels: dict[str, Any]

    @property
    def pairs(self) -> set[frozenset[str]]:
        return {frozenset(pair["keys"]) for pair in self.labels["pairs"]}

    @property
    def disagreeing(self) -> set[str]:
        return {
            key
            for anomaly in self.labels["anomalies"]
            if anomaly["expected_delta_minor"] != 0
            for key in anomaly["subjects"]
        }

    def clean_pairs(self) -> set[frozenset[str]]:
        return {pair for pair in self.pairs if not pair & self.disagreeing}


def generate(
    out: Path, difficulty: str, txns: int, *, seed: int = 19, causes: Sequence[str] = ()
) -> GeneratedDay:
    args = [
        "--date", DAY.isoformat(), "--out", str(out), "--txns", str(txns), "--seed", str(seed),
        "--difficulty", difficulty, "--config-dir", str(CONFIG),
    ]  # fmt: skip
    for cause in causes:
        args += ["--cause", cause]
    outcome = CliRunner().invoke(gen.app, args)
    assert outcome.exit_code == 0, (outcome.output, outcome.exception)
    loaded: dict[str, list[Any]] = {}
    for source, (filename, mapping_file) in SOURCES.items():
        mapping = load_mapping(CONFIG / "mappings" / mapping_file)
        content = read_csv((out / filename).read_bytes())
        assert content.bad == ()
        loaded[source] = [
            record_from_fields(source, row.natural_key, row.fields)
            for row in (normalise(r.values, mapping, CURRENCIES) for r in content.records)
        ]
    records = Records(
        ledger=tuple(loaded["ledger"]),
        gateway=tuple(loaded["gateway_txn"]),
        payouts=tuple(loaded["gateway_payout"]),
        bank=tuple(loaded["bank"]),
    )
    return GeneratedDay(records, json.loads((out / "labels.json").read_text(encoding="utf-8")))
