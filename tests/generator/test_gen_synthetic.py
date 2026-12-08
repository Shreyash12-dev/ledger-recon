"""Tests for tools/gen_synthetic.py, the project's test oracle.

Two halves, and both matter:

* every anomaly named in labels.json is genuinely in the files, with arithmetic
  that agrees with its label, and
* nothing in the files is anomalous without a label: every unlabelled row obeys
  the rule set exactly.

Rates, cutoffs and lags are read from the same config files the generator uses.
The checks recompute everything through recon.money and recon.clock rather than
trusting any value the generator wrote down.
"""

from __future__ import annotations

import ast
import csv
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import gen_synthetic as gen
import pytest
import yaml
from typer.testing import CliRunner, Result

from recon.clock import (
    business_days_after,
    format_date,
    format_local,
    format_utc,
    is_after_cutoff,
    to_utc,
)
from recon.money import RoundMode, apply_bps, format_amount, parse_amount

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config"
TOOL = REPO / "tools" / "gen_synthetic.py"

BUSINESS_DATE = date(2026, 12, 1)
TXNS = 3000
SEED = 11
RATE_SCALE = 10_000  # rates are basis points written at scale 10,000

WORLD: dict[str, Any] = yaml.safe_load((CONFIG / "synthetic.yaml").read_text(encoding="utf-8"))
RULES: dict[str, Any] = yaml.safe_load((CONFIG / WORLD["rules"]).read_text(encoding="utf-8"))
SCALE: int = RULES["rule_set"]["minor_unit_scale"]
SETTLE: dict[str, Any] = RULES["settlement"]
TZ: str = SETTLE["timezone"]
CUTOFF = time.fromisoformat(SETTLE["cutoff_local"])
HOLIDAYS: set[date] = set(
    yaml.safe_load((CONFIG / SETTLE["holidays_ref"]).read_text(encoding="utf-8"))["holidays"]
)
CREDIT_DATE = business_days_after(BUSINESS_DATE, SETTLE["lag_days"], HOLIDAYS)
SYS: dict[str, str] = WORLD["sources"]

CAUSES = (
    "FEE",
    "FEE_TAX",
    "REFUND_PARTIAL",
    "CHARGEBACK",
    "TIMING_CUTOFF",
    "TIMING_BANK",
    "FX_RATE",
    "ROUNDING",
    "DUPLICATE",
    "BANK_CHARGE",
    "UNIDENTIFIED",
)
FILES = ("ledger.csv", "gateway_txn.csv", "gateway_payout.csv", "bank.csv", "labels.json")
HEADERS = {
    # entry_id is not in the phase prompt: without it a refund and its capture,
    # or two duplicate webhooks, would share a ledger natural key.
    "ledger.csv": [
        "entry_id", "order_id", "payment_ref", "amount", "currency", "instrument", "scope",
        "event_type", "occurred_at_local", "tz", "booked_rate",
    ],
    "gateway_txn.csv": [
        "payment_id", "order_id", "gross", "fee", "tax", "net", "currency", "settle_currency",
        "conv_rate", "instrument", "scope", "event_type", "payout_utr", "captured_at",
        "settled_at",
    ],
    "gateway_payout.csv": [
        "utr", "gross", "fee", "tax", "adjustment", "net", "txn_count", "initiated_at",
        "expected_credit_date",
    ],
    "bank.csv": ["stmt_ref", "utr", "amount", "narration", "value_date"],
}  # fmt: skip

Row = dict[str, str]


# --- loading a generated day -------------------------------------------------


def read_csv(path: Path) -> tuple[list[str], list[Row]]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        return list(reader.fieldnames or []), rows


@dataclass
class Day:
    out: Path
    difficulty: str
    headers: dict[str, list[str]]
    ledger: list[Row]
    gateway: list[Row]
    payouts: list[Row]
    bank: list[Row]
    labels: dict[str, Any]
    records: dict[str, Row] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for row in self.ledger:
            self.records[f"ledger:{SYS['ledger']}:{row['entry_id']}"] = row
        for row in self.gateway:
            self.records[f"gw:{SYS['gateway']}:{row['payment_id']}"] = row
        for row in self.payouts:
            self.records[f"payout:{SYS['gateway']}:{row['utr']}"] = row
        for row in self.bank:
            self.records[f"bank:{SYS['bank']}:{row['stmt_ref']}"] = row

    @property
    def anomalies(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self.labels["anomalies"]
        return result

    @property
    def knobs(self) -> dict[str, Any]:
        result: dict[str, Any] = WORLD["difficulty"][self.difficulty]
        return result

    def true_ref(self, row: Row) -> str:
        """The payment id a ledger row truly refers to, even if its ref was damaged."""
        for damage in self.labels["ref_damage"]:
            if damage["subject"] == ledger_key(row):
                return str(damage["counterpart"]).rsplit(":", 1)[1]
        return row["payment_ref"]

    def of(self, cause: str) -> list[dict[str, Any]]:
        return [a for a in self.anomalies if a["cause"] == cause]

    def subjects(self, *causes: str) -> set[str]:
        return {
            key
            for a in self.anomalies
            if not causes or a["cause"] in causes
            for key in a["subjects"]
        }

    def pick(self, label: dict[str, Any], prefix: str, field_name: str = "subjects") -> list[Row]:
        return [self.records[k] for k in label[field_name] if k.startswith(prefix + ":")]


def ledger_key(row: Row) -> str:
    return f"ledger:{SYS['ledger']}:{row['entry_id']}"


def gw_key(row: Row) -> str:
    return f"gw:{SYS['gateway']}:{row['payment_id']}"


def payout_key(row: Row) -> str:
    return f"payout:{SYS['gateway']}:{row['utr']}"


def bank_key(row: Row) -> str:
    return f"bank:{SYS['bank']}:{row['stmt_ref']}"


def run_cli(out: Path, *extra: str, seed: int = SEED, txns: int = TXNS) -> Result:
    args = [
        "--date", BUSINESS_DATE.isoformat(), "--out", str(out), "--txns", str(txns),
        "--seed", str(seed), "--config-dir", str(CONFIG), *extra,
    ]  # fmt: skip
    return CliRunner().invoke(gen.app, args)


def generate(out: Path, difficulty: str, *extra: str, seed: int = SEED) -> Day:
    result = run_cli(out, "--difficulty", difficulty, *extra, seed=seed)
    assert result.exit_code == 0, (result.output, result.exception)
    headers: dict[str, list[str]] = {}
    tables: dict[str, list[Row]] = {}
    for name in HEADERS:
        headers[name], tables[name] = read_csv(out / name)
    return Day(
        out=out,
        difficulty=difficulty,
        headers=headers,
        ledger=tables["ledger.csv"],
        gateway=tables["gateway_txn.csv"],
        payouts=tables["gateway_payout.csv"],
        bank=tables["bank.csv"],
        labels=json.loads((out / "labels.json").read_text(encoding="utf-8")),
    )


@pytest.fixture(scope="module", params=[d.value for d in gen.Difficulty])
def day(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Day:
    difficulty: str = request.param
    return generate(tmp_path_factory.mktemp(difficulty), difficulty)


@pytest.fixture(scope="module")
def normal_day(tmp_path_factory: pytest.TempPathFactory) -> Day:
    return generate(tmp_path_factory.mktemp("normal_only"), "normal")


@pytest.fixture(scope="module")
def hard_day(tmp_path_factory: pytest.TempPathFactory) -> Day:
    return generate(tmp_path_factory.mktemp("hard_only"), "hard")


# --- arithmetic helpers, all through recon.money ------------------------------


def amt(text: str) -> int:
    return parse_amount(text, SCALE)


def rate(text: str) -> int:
    return parse_amount(text, RATE_SCALE)


def fee_rule(instrument: str, scope: str) -> dict[str, Any]:
    matches = [
        r
        for r in RULES["fees"]
        if instrument in r["applies_to"]["instrument"] and r["applies_to"]["scope"] == scope
    ]
    assert len(matches) == 1, f"no single fee rule for {instrument}/{scope}"
    return matches[0]


def rule_mode(rule: dict[str, Any]) -> RoundMode:
    return RoundMode(rule["rounding"]["mode"])


def expected_fee_tax(gross: int, rule: dict[str, Any]) -> tuple[int, int]:
    mode = rule_mode(rule)
    fee = apply_bps(gross, rule["rate_bps"], mode) + rule["fixed_minor"]
    base = fee if rule["tax"]["base"] == "fee" else gross
    return fee, apply_bps(base, rule["tax"]["rate_bps"], mode)


def utc(text: str) -> datetime:
    return to_utc(text, "UTC")


def local_wall(text: str) -> datetime:
    return datetime.fromisoformat(text)


def gw_by_id(d: Day) -> dict[str, Row]:
    return {row["payment_id"]: row for row in d.gateway}


def ledger_by_payment(d: Day) -> dict[str, list[Row]]:
    """Ledger rows by the payment they truly refer to (see ``Day.true_ref``)."""
    found: dict[str, list[Row]] = defaultdict(list)
    for row in d.ledger:
        found[d.true_ref(row)].append(row)
    return found


def split_parts(d: Day) -> dict[str, int]:
    """Refund amounts deducted from a payout without being a member of it, by UTR."""
    parts: dict[str, int] = defaultdict(int)
    for label in d.of("REFUND_PARTIAL"):
        for part in label["detail"].get("split", []):
            utr = part["payout"].rsplit(":", 1)[1]
            parts[utr] += part["allocated_minor"]
    return parts


# --- CLI contract -----------------------------------------------------------


def test_writes_exactly_the_five_files(day: Day) -> None:
    assert sorted(p.name for p in day.out.iterdir()) == sorted(FILES)


def test_csv_headers(day: Day) -> None:
    assert day.headers == HEADERS


def test_labels_metadata(day: Day) -> None:
    assert day.labels["business_date"] == BUSINESS_DATE.isoformat()
    assert day.labels["seed"] == SEED
    assert day.labels["txns"] == TXNS
    assert day.labels["difficulty"] == day.difficulty
    assert day.labels["rule_set"] == {
        "id": RULES["rule_set"]["id"],
        "version": RULES["rule_set"]["version"],
    }


def test_txns_counts_captures(day: Day) -> None:
    gw_captures = [r for r in day.gateway if r["event_type"] == "capture"]
    ledger_captures = [r for r in day.ledger if r["event_type"] == "capture"]
    assert len(gw_captures) == TXNS
    # Each DUPLICATE adds one extra ledger row for a capture the gateway saw once.
    assert len(ledger_captures) == TXNS + len(day.of("DUPLICATE"))


def test_cause_option_overrides_the_default_count(tmp_path: Path) -> None:
    d = generate(tmp_path, "normal", "--cause", "FEE=5", "--cause", "ROUNDING=0")
    counts = Counter(a["cause"] for a in d.anomalies)
    default = WORLD["difficulty"]["normal"]["default_cause_count"]
    assert counts["FEE"] == 5
    assert counts["ROUNDING"] == 0
    assert all(counts[c] == default for c in CAUSES if c not in {"FEE", "ROUNDING"})


@pytest.mark.parametrize("bad", ["BOGUS=1", "FEE", "FEE=-1", "FEE=x", "fee=1", "FEE=1=2"])
def test_cause_option_rejects_bad_values(tmp_path: Path, bad: str) -> None:
    result = run_cli(tmp_path, "--cause", bad)
    assert result.exit_code != 0
    assert not (tmp_path / "labels.json").exists()


def test_too_many_anomalies_for_the_transaction_count_is_refused(tmp_path: Path) -> None:
    result = run_cli(tmp_path, "--cause", "FEE=20", txns=10)
    assert result.exit_code != 0
    assert not (tmp_path / "labels.json").exists()


# --- determinism ------------------------------------------------------------


def file_bytes(out: Path) -> dict[str, bytes]:
    return {name: (out / name).read_bytes() for name in FILES}


@pytest.mark.parametrize("difficulty", [d.value for d in gen.Difficulty])
def test_same_seed_is_byte_identical(tmp_path: Path, difficulty: str) -> None:
    first = generate(tmp_path / "a", difficulty)
    second = generate(tmp_path / "b", difficulty)
    assert file_bytes(first.out) == file_bytes(second.out)


def test_different_seed_gives_different_data(tmp_path: Path) -> None:
    first = generate(tmp_path / "a", "normal", seed=1)
    second = generate(tmp_path / "b", "normal", seed=2)
    assert file_bytes(first.out) != file_bytes(second.out)


def test_output_does_not_depend_on_the_hash_seed(tmp_path: Path) -> None:
    # Iterating a set of strings follows PYTHONHASHSEED. A generator that does so
    # anywhere produces different bytes in two processes with different seeds.
    outputs = []
    for hash_seed in ("0", "4242"):
        out = tmp_path / hash_seed
        env = {**os.environ, "PYTHONHASHSEED": hash_seed}
        args = [
            sys.executable, str(TOOL), "--date", BUSINESS_DATE.isoformat(), "--txns", "600",
            "--seed", str(SEED), "--difficulty", "hard", "--out", str(out),
            "--config-dir", str(CONFIG),
        ]  # fmt: skip
        subprocess.run(args, env=env, cwd=REPO, check=True, capture_output=True)  # noqa: S603
        outputs.append(file_bytes(out))
    assert outputs[0] == outputs[1]


# --- formatting: everything written by money.format_amount and recon.clock -----

AMOUNT_COLUMNS = {
    "ledger": ["amount"],
    "gateway": ["gross", "fee", "tax", "net"],
    "payouts": ["gross", "fee", "tax", "adjustment", "net"],
    "bank": ["amount"],
}


def test_amounts_are_written_by_format_amount(day: Day) -> None:
    for table, columns in AMOUNT_COLUMNS.items():
        for row in getattr(day, table):
            for column in columns:
                text = row[column]
                assert format_amount(amt(text), SCALE) == text, (table, column, text)


def test_rates_are_canonical(day: Day) -> None:
    for row, column in [(r, "booked_rate") for r in day.ledger] + [
        (r, "conv_rate") for r in day.gateway
    ]:
        text = row[column]
        assert text == "" or format_amount(rate(text), RATE_SCALE) == text


def test_utc_timestamps_are_written_by_format_utc(day: Day) -> None:
    texts = [r["captured_at"] for r in day.gateway]
    texts += [r["settled_at"] for r in day.gateway if r["settled_at"]]
    texts += [r["initiated_at"] for r in day.payouts]
    for text in texts:
        assert format_utc(utc(text)) == text


def test_local_timestamps_are_written_by_format_local(day: Day) -> None:
    for row in day.ledger:
        assert format_local(local_wall(row["occurred_at_local"])) == row["occurred_at_local"]
        assert row["tz"] == TZ


def test_dates_are_written_by_format_date(day: Day) -> None:
    texts = [r["expected_credit_date"] for r in day.payouts] + [r["value_date"] for r in day.bank]
    for text in texts:
        assert format_date(date.fromisoformat(text)) == text


@pytest.mark.parametrize(
    ("table", "column"),
    [("ledger", "entry_id"), ("gateway", "payment_id"), ("payouts", "utr"), ("bank", "stmt_ref")],
)
def test_record_ids_are_unique_and_clean(day: Day, table: str, column: str) -> None:
    ids = [row[column] for row in getattr(day, table)]
    assert len(ids) == len(set(ids))
    assert all(i and i == i.strip() for i in ids)


# --- unlabelled rows obey the rules exactly -------------------------------------


def test_unlabelled_gateway_captures_follow_the_fee_rule(day: Day) -> None:
    labelled = day.subjects()
    for row in day.gateway:
        if row["event_type"] != "capture" or gw_key(row) in labelled:
            continue
        gross = amt(row["gross"])
        fee, tax = expected_fee_tax(gross, fee_rule(row["instrument"], row["scope"]))
        assert (amt(row["fee"]), amt(row["tax"])) == (fee, tax), row
        assert amt(row["net"]) == gross - fee - tax, row


def test_every_refund_and_chargeback_is_labelled(day: Day) -> None:
    labelled = day.subjects("REFUND_PARTIAL", "CHARGEBACK")
    for row in day.gateway:
        if row["event_type"] != "capture":
            assert gw_key(row) in labelled, row
    for row in day.ledger:
        if row["event_type"] != "capture":
            assert ledger_key(row) in labelled, row


def test_unlabelled_ledger_captures_agree_with_the_gateway(day: Day) -> None:
    labelled = day.subjects()
    gateway = gw_by_id(day)
    fx_mode = RoundMode(WORLD["fx"]["rounding"])
    for row in day.ledger:
        if row["event_type"] != "capture" or ledger_key(row) in labelled:
            continue
        g = gateway[day.true_ref(row)]
        assert g["order_id"] == row["order_id"]
        assert (g["instrument"], g["scope"]) == (row["instrument"], row["scope"])
        assert g["settle_currency"] == RULES["rule_set"]["currency"]
        if row["scope"] == "domestic":
            assert row["currency"] == g["currency"] == RULES["rule_set"]["currency"]
            assert row["booked_rate"] == g["conv_rate"] == ""
            assert amt(row["amount"]) == amt(g["gross"])
        else:
            assert row["currency"] == g["currency"] == WORLD["fx"]["currency"]
            assert row["booked_rate"] == g["conv_rate"] != ""
            assert amt(g["gross"]) == apply_bps(amt(row["amount"]), rate(g["conv_rate"]), fx_mode)


def test_unlabelled_captures_happen_on_the_day_before_cutoff(day: Day) -> None:
    labelled = day.subjects()
    gateway = gw_by_id(day)
    for row in day.ledger:
        if row["event_type"] != "capture" or ledger_key(row) in labelled:
            continue
        wall = local_wall(row["occurred_at_local"])
        assert wall.date() == BUSINESS_DATE
        assert not is_after_cutoff(wall, CUTOFF)
        assert to_utc(row["occurred_at_local"], row["tz"]) == utc(
            gateway[day.true_ref(row)]["captured_at"]
        )


def test_gateway_and_ledger_link_one_to_one(day: Day) -> None:
    ledger = ledger_by_payment(day)
    duplicated = {r["payment_ref"] for k in day.subjects("DUPLICATE") for r in [day.records[k]]}
    for row in day.gateway:
        linked = ledger.get(row["payment_id"], [])
        if row["event_type"] == "chargeback":
            assert linked == []
        elif row["payment_id"] in duplicated:
            assert len(linked) == 2
        else:
            assert len(linked) == 1, row
    ids = gw_by_id(day)
    for row in day.ledger:
        assert day.true_ref(row) in ids, row


def test_payout_arithmetic(day: Day) -> None:
    members: dict[str, list[Row]] = defaultdict(list)
    for row in day.gateway:
        if row["payout_utr"]:
            members[row["payout_utr"]].append(row)
    assert set(members) <= {p["utr"] for p in day.payouts}
    parts = split_parts(day)
    for p in day.payouts:
        rows = members[p["utr"]]
        captures = [r for r in rows if r["event_type"] == "capture"]
        others = [r for r in rows if r["event_type"] != "capture"]
        gross, fee, tax = amt(p["gross"]), amt(p["fee"]), amt(p["tax"])
        adjustment, net = amt(p["adjustment"]), amt(p["net"])
        assert int(p["txn_count"]) == len(rows)
        assert gross == sum(amt(r["gross"]) for r in captures)
        # The payout summary carries what was actually withheld, even where a
        # transaction line misreports its own fee or tax (FEE, FEE_TAX).
        assert fee + tax == sum(amt(r["gross"]) - amt(r["net"]) for r in captures)
        assert adjustment == sum(amt(r["net"]) for r in others) + parts[p["utr"]]
        assert net == gross - fee - tax + adjustment
        assert net == sum(amt(r["net"]) for r in rows) + parts[p["utr"]]
        assert net > 0
        for r in rows:
            assert r["settled_at"] == p["initiated_at"]


def test_payout_dates(day: Day) -> None:
    initiated_local = time.fromisoformat(WORLD["payout"]["initiated_local"])
    for p in day.payouts:
        assert date.fromisoformat(p["expected_credit_date"]) == CREDIT_DATE
        local = utc(p["initiated_at"]).astimezone(ZoneInfo(TZ))
        assert local.date() == CREDIT_DATE
        assert local.time() == initiated_local


def test_bank_credits_match_payouts(day: Day) -> None:
    waiting = day.subjects("TIMING_BANK")
    by_utr: dict[str, list[Row]] = defaultdict(list)
    for line in day.bank:
        if line["utr"]:
            by_utr[line["utr"]].append(line)
    assert set(by_utr) <= {p["utr"] for p in day.payouts}
    for p in day.payouts:
        lines = by_utr.get(p["utr"], [])
        if payout_key(p) in waiting:
            assert lines == []
            continue
        assert len(lines) == 1, p
        assert amt(lines[0]["amount"]) == amt(p["net"])
        assert date.fromisoformat(lines[0]["value_date"]) == date.fromisoformat(
            p["expected_credit_date"]
        )


def test_nothing_unexplained_is_left_unlabelled(day: Day) -> None:
    # Every record that cannot reconcile on its own must be some label's subject.
    unsettled = {gw_key(r) for r in day.gateway if not r["payout_utr"]}
    assert unsettled <= day.subjects("TIMING_CUTOFF", "REFUND_PARTIAL")
    no_utr = {bank_key(b) for b in day.bank if not b["utr"]}
    assert no_utr == day.subjects("BANK_CHARGE", "UNIDENTIFIED")
    credited = {b["utr"] for b in day.bank if b["utr"]}
    uncredited = {payout_key(p) for p in day.payouts if p["utr"] not in credited}
    assert uncredited == day.subjects("TIMING_BANK")
    late = {
        ledger_key(r)
        for r in day.ledger
        if r["event_type"] == "capture"
        and is_after_cutoff(local_wall(r["occurred_at_local"]), CUTOFF)
    }
    assert late <= day.subjects("TIMING_CUTOFF", "DUPLICATE")


# --- labels: shape and coverage ---------------------------------------------


def walk(value: object) -> list[object]:
    if isinstance(value, dict):
        return [value, *[x for v in value.values() for x in walk(v)]]
    if isinstance(value, list):
        return [value, *[x for v in value for x in walk(v)]]
    return [value]


def test_labels_contain_no_floats(day: Day) -> None:
    assert not any(isinstance(v, float) for v in walk(day.labels))


def test_every_cause_is_present_at_the_default_count(day: Day) -> None:
    counts = Counter(a["cause"] for a in day.anomalies)
    assert counts == dict.fromkeys(CAUSES, day.knobs["default_cause_count"])


def test_label_shape(day: Day) -> None:
    for a in day.anomalies:
        assert set(a) == {
            "cause", "subjects", "references", "expected_delta_minor", "note", "detail",
        }  # fmt: skip
        assert a["cause"] in CAUSES
        assert a["subjects"]
        assert a["subjects"] == sorted(a["subjects"])
        assert a["references"] == sorted(a["references"])
        assert type(a["expected_delta_minor"]) is int
        assert isinstance(a["note"], str)
        assert a["note"]
        assert isinstance(a["detail"], dict)


def test_labels_are_ordered_by_cause_then_subjects(day: Day) -> None:
    order = [(CAUSES.index(a["cause"]), a["subjects"]) for a in day.anomalies]
    assert order == sorted(order)


def test_every_subject_is_a_record_in_the_files(day: Day) -> None:
    for a in day.anomalies:
        for key in a["subjects"]:
            assert key in day.records, (a["cause"], key)


def test_no_record_is_the_subject_of_two_anomalies(day: Day) -> None:
    keys = [k for a in day.anomalies for k in a["subjects"]]
    assert len(keys) == len(set(keys))


# --- each cause is genuinely present, with arithmetic matching its label --------


def test_fee(day: Day) -> None:
    for label in day.of("FEE"):
        [g] = day.pick(label, "gw")
        [led] = day.pick(label, "ledger")
        gross = amt(g["gross"])
        fee, _ = expected_fee_tax(gross, fee_rule(g["instrument"], g["scope"]))
        assert amt(led["amount"]) == gross
        assert (amt(g["fee"]), amt(g["tax"])) == (0, 0)  # the report hides the fee
        assert amt(g["net"]) == gross - fee  # ...but it was withheld
        delta = amt(g["net"]) - (gross - amt(g["fee"]) - amt(g["tax"]))
        assert delta == -fee == label["expected_delta_minor"]


def test_fee_tax(day: Day) -> None:
    for label in day.of("FEE_TAX"):
        [g] = day.pick(label, "gw")
        [led] = day.pick(label, "ledger")
        gross = amt(g["gross"])
        fee, tax = expected_fee_tax(gross, fee_rule(g["instrument"], g["scope"]))
        assert amt(led["amount"]) == gross
        assert (amt(g["fee"]), amt(g["tax"])) == (fee, 0)  # the report hides the tax
        assert amt(g["net"]) == gross - fee - tax  # ...but it was withheld
        delta = amt(g["net"]) - (gross - amt(g["fee"]) - amt(g["tax"]))
        assert delta == -tax == label["expected_delta_minor"]


def test_rounding(day: Day) -> None:
    absorb = RULES["tolerances"]["rounding_absorb_minor"]
    for label in day.of("ROUNDING"):
        [g] = day.pick(label, "gw")
        [led] = day.pick(label, "ledger")
        rule = fee_rule(g["instrument"], g["scope"])
        gross = amt(g["gross"])
        fee, rule_tax = expected_fee_tax(gross, rule)
        reported_tax = amt(g["tax"])
        assert amt(led["amount"]) == gross
        assert amt(g["fee"]) == fee
        assert reported_tax != rule_tax
        # The gateway rounded the same tax a different way, not some other number.
        assert reported_tax in {apply_bps(fee, rule["tax"]["rate_bps"], m) for m in RoundMode}
        assert amt(g["net"]) == gross - fee - reported_tax  # the row is self-consistent
        delta = amt(g["net"]) - (gross - fee - rule_tax)
        assert delta == label["expected_delta_minor"]
        assert 0 < abs(delta) <= absorb


def test_fx_rate(day: Day) -> None:
    fx = WORLD["fx"]
    mode = RoundMode(fx["rounding"])
    for label in day.of("FX_RATE"):
        [g] = day.pick(label, "gw")
        [led] = day.pick(label, "ledger")
        units = amt(led["amount"])
        book, conv = rate(led["booked_rate"]), rate(g["conv_rate"])
        assert led["currency"] == g["currency"] == fx["currency"]
        assert g["settle_currency"] == RULES["rule_set"]["currency"]
        assert (g["instrument"], g["scope"]) == ("card", "international")
        assert (book, conv) == (fx["book_rate_bps"], fx["gateway_rate_bps"])
        gross = amt(g["gross"])
        assert gross == apply_bps(units, conv, mode)
        fee, tax = expected_fee_tax(gross, fee_rule("card", "international"))
        assert (amt(g["fee"]), amt(g["tax"])) == (fee, tax)  # two causes, one row
        assert amt(g["net"]) == gross - fee - tax
        delta = gross - apply_bps(units, book, mode)
        assert delta == label["expected_delta_minor"] != 0


def test_duplicate(day: Day) -> None:
    window = WORLD["duplicate"]["delay_seconds"]
    for label in day.of("DUPLICATE"):
        rows = day.pick(label, "ledger")
        [g] = day.pick(label, "gw", "references")
        assert len(rows) == 2
        first, second = sorted(rows, key=lambda r: r["occurred_at_local"])
        assert first["entry_id"] != second["entry_id"]
        for key in ("payment_ref", "order_id", "amount", "currency", "event_type"):
            assert first[key] == second[key]
        assert first["payment_ref"] == g["payment_id"]
        gap = local_wall(second["occurred_at_local"]) - local_wall(first["occurred_at_local"])
        assert gap.days == 0
        assert gap.microseconds == 0
        assert window["min"] <= gap.seconds <= window["max"]
        assert to_utc(first["occurred_at_local"], first["tz"]) == utc(g["captured_at"])
        assert label["expected_delta_minor"] == -amt(first["amount"])


def test_timing_cutoff(day: Day) -> None:
    for label in day.of("TIMING_CUTOFF"):
        [g] = day.pick(label, "gw")
        [led] = day.pick(label, "ledger")
        wall = local_wall(led["occurred_at_local"])
        assert wall.date() == BUSINESS_DATE
        assert is_after_cutoff(wall, CUTOFF)
        assert to_utc(led["occurred_at_local"], led["tz"]) == utc(g["captured_at"])
        assert (g["payout_utr"], g["settled_at"]) == ("", "")  # next cycle
        gross = amt(g["gross"])
        assert amt(led["amount"]) == gross  # the amounts agree exactly
        fee, tax = expected_fee_tax(gross, fee_rule(g["instrument"], g["scope"]))
        assert amt(g["net"]) == gross - fee - tax
        assert label["expected_delta_minor"] == 0


def test_timing_bank(day: Day) -> None:
    credited = {b["utr"] for b in day.bank}
    for label in day.of("TIMING_BANK"):
        [p] = day.pick(label, "payout")
        assert p["utr"] not in credited
        assert label["expected_delta_minor"] == -amt(p["net"])


def test_bank_charge(day: Day) -> None:
    bank = WORLD["bank"]
    charge = bank["charge_minor"]
    expected = -(
        charge + apply_bps(charge, bank["charge_tax_bps"], RoundMode(bank["charge_rounding"]))
    )
    for label in day.of("BANK_CHARGE"):
        [line] = day.pick(label, "bank")
        assert line["utr"] == ""
        assert amt(line["amount"]) == expected == label["expected_delta_minor"]
        assert date.fromisoformat(line["value_date"]) == CREDIT_DATE


def test_unidentified(day: Day) -> None:
    bounds = WORLD["bank"]["unidentified_minor"]
    known = {amt(p["net"]) for p in day.payouts} | {amt(g["net"]) for g in day.gateway}
    for label in day.of("UNIDENTIFIED"):
        [line] = day.pick(label, "bank")
        amount = amt(line["amount"])
        assert line["utr"] == ""
        assert bounds["min"] <= amount <= bounds["max"]
        assert amount not in known  # no accidental match to a real origin
        assert label["expected_delta_minor"] == amount


def test_refund_partial(day: Day) -> None:
    payouts = {p["utr"] for p in day.payouts}
    for label in day.of("REFUND_PARTIAL"):
        [g] = day.pick(label, "gw")
        [led] = day.pick(label, "ledger")
        [orig_g] = day.pick(label, "gw", "references")
        [orig_l] = day.pick(label, "ledger", "references")
        refund = amt(g["gross"])
        assert g["event_type"] == led["event_type"] == "refund"
        assert amt(led["amount"]) == refund == amt(g["net"])
        assert (amt(g["fee"]), amt(g["tax"])) == (0, 0)
        assert led["payment_ref"] == g["payment_id"]
        assert g["order_id"] == led["order_id"] == orig_g["order_id"] == orig_l["order_id"]
        assert orig_g["event_type"] == orig_l["event_type"] == "capture"
        assert orig_l["payment_ref"] == orig_g["payment_id"]
        assert 0 < -refund < amt(orig_g["gross"])  # partial, not full
        assert orig_g["payout_utr"]  # the original settled
        assert label["expected_delta_minor"] == refund
        split = label["detail"].get("split")
        if day.knobs["split_refunds"]:
            assert g["payout_utr"] == ""
            assert split is not None
            assert len(split) == 2
            utrs = [part["payout"].rsplit(":", 1)[1] for part in split]
            assert len(set(utrs)) == 2
            assert set(utrs) <= payouts
            assert all(part["allocated_minor"] < 0 for part in split)
            assert sum(part["allocated_minor"] for part in split) == refund
        else:
            assert split is None
            assert g["payout_utr"] in payouts


def test_chargeback(day: Day) -> None:
    cb = RULES["chargeback"]
    mode = rule_mode(cb)
    files = set(day.records)
    ledger = ledger_by_payment(day)
    payouts = {p["utr"] for p in day.payouts}
    for label in day.of("CHARGEBACK"):
        [g] = day.pick(label, "gw")
        assert g["event_type"] == "chargeback"
        assert ledger.get(g["payment_id"], []) == []  # nothing in the ledger to match
        gross, fee, tax = amt(g["gross"]), amt(g["fee"]), amt(g["tax"])
        assert gross < 0
        assert fee == cb["fixed_fee_minor"]
        assert tax == apply_bps(fee, cb["tax"]["rate_bps"], mode)
        assert amt(g["net"]) == gross - fee - tax
        assert label["expected_delta_minor"] == amt(g["net"])
        assert g["payout_utr"] in payouts
        [original] = label["references"]
        assert original.startswith(f"gw:{SYS['gateway']}:")
        assert original not in files  # the capture is weeks old: not in today's files
        detail = label["detail"]
        assert detail["original_gross_minor"] == -gross
        captured_on = date.fromisoformat(detail["original_captured_on"])
        assert (BUSINESS_DATE - captured_on).days == day.knobs["chargeback_age_days"]


def test_design_doc_worked_chargeback_arithmetic() -> None:
    # 4,200.00 + 1,500.00 fee + 270.00 GST = 5,970.00, via the configured rule.
    cb = RULES["chargeback"]
    fee = cb["fixed_fee_minor"]
    tax = apply_bps(fee, cb["tax"]["rate_bps"], rule_mode(cb))
    assert -420_000 - fee - tax == -597_000


# --- hard difficulty --------------------------------------------------------


def test_hard_payouts_are_bigger(normal_day: Day, hard_day: Day) -> None:
    def biggest(d: Day) -> int:
        return max(int(p["txn_count"]) for p in d.payouts)

    assert biggest(hard_day) > biggest(normal_day)


def test_hard_has_identical_amounts_inside_one_payout(hard_day: Day) -> None:
    run = hard_day.knobs["identical_amount_run"]
    labelled = hard_day.subjects()
    groups: Counter[tuple[str, str]] = Counter(
        (g["payout_utr"], g["gross"])
        for g in hard_day.gateway
        if g["event_type"] == "capture" and g["payout_utr"] and gw_key(g) not in labelled
    )
    assert max(groups.values()) >= run >= 2


def test_hard_refunds_are_split_across_two_payouts(hard_day: Day) -> None:
    labels = hard_day.of("REFUND_PARTIAL")
    assert labels
    assert all(len(a["detail"]["split"]) == 2 for a in labels)


def test_hard_chargeback_is_three_weeks_old(hard_day: Day) -> None:
    for label in hard_day.of("CHARGEBACK"):
        captured_on = date.fromisoformat(label["detail"]["original_captured_on"])
        assert (BUSINESS_DATE - captured_on).days == 21


def test_hard_has_a_narration_that_stresses_csv_quoting(hard_day: Day) -> None:
    assert any(
        "," in b["narration"] and '"' in b["narration"] and "\n" in b["narration"]
        for b in hard_day.bank
    )


# --- the generator does no arithmetic or formatting of its own ------------------

BANNED_NAMES = {"float", "round", "timedelta", "Decimal", "Fraction"}
BANNED_ATTRIBUTES = {"isoformat", "strftime", "astimezone", "timestamp", "fromtimestamp"}
BANNED_MODULES = {"decimal", "fractions"}


def test_generator_routes_amounts_and_dates_through_recon() -> None:
    tree = ast.parse(TOOL.read_text(encoding="utf-8"))
    problems: list[str] = []
    imported: set[str] = set()
    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Constant) and isinstance(node.value, float | complex):
            problems.append(f"{line}: float literal")
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            problems.append(f"{line}: {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in BANNED_ATTRIBUTES:
            problems.append(f"{line}: .{node.attr}")
        elif isinstance(node, ast.BinOp | ast.AugAssign) and isinstance(
            node.op, ast.Div | ast.FloorDiv | ast.Mod
        ):
            problems.append(f"{line}: division or remainder belongs in recon.money")
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            names = {a.name for a in node.names}
            if node.module.split(".")[0] in BANNED_MODULES or names & BANNED_NAMES:
                problems.append(f"{line}: from {node.module} import {sorted(names)}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
                if alias.name.split(".")[0] in BANNED_MODULES:
                    problems.append(f"{line}: import {alias.name}")
    assert problems == []
    assert {"recon.money", "recon.clock"} <= imported
