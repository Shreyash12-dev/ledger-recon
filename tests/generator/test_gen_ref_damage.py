"""Damaged gateway references on hard days, so stage 2 has real work end to end.

After a hard day is built, a configured share of clean domestic ledger captures
has its payment_ref written missing, truncated or case-mangled. labels.json
lists each one under ``ref_damage`` with its true counterpart, so a test can
tell a correct amount-and-date match from a lucky one.
"""

from __future__ import annotations

import csv
import json
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import gen_synthetic as gen
import pytest
import yaml
from typer.testing import CliRunner

CONFIG = Path(__file__).resolve().parents[2] / "config"
WORLD: dict[str, Any] = yaml.safe_load((CONFIG / "synthetic.yaml").read_text(encoding="utf-8"))
DAMAGE: dict[str, Any] = WORLD["reference_damage"]
TXNS = 2_000


def generate(out: Path, difficulty: str) -> Path:
    args = [
        "--date", date(2026, 12, 1).isoformat(), "--out", str(out), "--txns", str(TXNS),
        "--seed", "13", "--difficulty", difficulty, "--config-dir", str(CONFIG),
    ]  # fmt: skip
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    return out


def labels(day: Path) -> dict[str, Any]:
    result: dict[str, Any] = json.loads((day / "labels.json").read_text(encoding="utf-8"))
    return result


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


@pytest.fixture(scope="module")
def hard(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return generate(tmp_path_factory.mktemp("hard"), "hard")


@pytest.mark.parametrize("difficulty", ["easy", "normal"])
def test_only_hard_days_are_damaged(tmp_path: Path, difficulty: str) -> None:
    assert WORLD["difficulty"][difficulty]["damaged_ref_per_10000"] == 0
    assert labels(generate(tmp_path, difficulty))["ref_damage"] == []


def test_the_configured_share_of_captures_is_damaged(hard: Path) -> None:
    share = WORLD["difficulty"]["hard"]["damaged_ref_per_10000"]
    assert share > 0
    assert len(labels(hard)["ref_damage"]) == TXNS * share // 10_000


def test_every_kind_appears_and_no_other(hard: Path) -> None:
    kinds = Counter(d["kind"] for d in labels(hard)["ref_damage"])
    assert set(kinds) == set(DAMAGE["kind_weights"]) == {"missing", "truncated", "case_mangled"}


def test_each_label_describes_the_file_and_names_the_true_counterpart(hard: Path) -> None:
    day = labels(hard)
    ledger = {f"ledger:internal:{r['entry_id']}": r for r in rows(hard / "ledger.csv")}
    gateway = {f"gw:razorpay:{r['payment_id']}": r for r in rows(hard / "gateway_txn.csv")}
    pairs = {frozenset(p["keys"]) for p in day["pairs"]}
    keep = DAMAGE["truncate_to_chars"]
    for damage in day["ref_damage"]:
        row = ledger[damage["subject"]]
        true_id = gateway[damage["counterpart"]]["payment_id"]
        assert frozenset((damage["subject"], damage["counterpart"])) in pairs
        assert row["payment_ref"] == damage["written_ref"] != true_id
        match damage["kind"]:
            case "missing":
                assert damage["written_ref"] == ""
            case "truncated":
                assert damage["written_ref"] == true_id[:keep]
                assert len(damage["written_ref"]) < len(true_id)
            case "case_mangled":
                assert damage["written_ref"].casefold() == true_id.casefold()


def test_only_clean_domestic_captures_are_damaged(hard: Path) -> None:
    day = labels(hard)
    ledger = {f"ledger:internal:{r['entry_id']}": r for r in rows(hard / "ledger.csv")}
    involved = {key for a in day["anomalies"] for key in (*a["subjects"], *a["references"])}
    for damage in day["ref_damage"]:
        row = ledger[damage["subject"]]
        assert damage["subject"] not in involved
        assert damage["counterpart"] not in involved
        assert (row["event_type"], row["scope"]) == ("capture", "domestic")


def test_labels_are_in_subject_order(hard: Path) -> None:
    subjects = [d["subject"] for d in labels(hard)["ref_damage"]]
    assert subjects == sorted(subjects)
    assert len(subjects) == len(set(subjects))


def test_damage_is_deterministic(tmp_path: Path) -> None:
    first = generate(tmp_path / "a", "hard")
    second = generate(tmp_path / "b", "hard")
    for name in ("ledger.csv", "labels.json"):
        assert (first / name).read_bytes() == (second / name).read_bytes()
