"""The first two stages on generated days, checked against the generator's ground truth.

``labels.json`` says which records truly belong together (``pairs``) and which
of them still disagree (anomalies with a non-zero delta). A match is confirmed
only if its principal records are a labelled pair and none of them is the
subject of a disagreeing anomaly. Anything else is a false match and fails.

These tests are pure: generated CSVs are read and canonicalised exactly as
ingest does, without a database.
"""

from __future__ import annotations

import dataclasses
import json
import random
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import gen_synthetic as gen
import pytest
from engine_factories import CONFIG, RULES
from typer.testing import CliRunner

from recon.adapters.csv_source import read_csv
from recon.adapters.mapping import load_currencies, load_mapping
from recon.canonical.normalize import normalise
from recon.engine.cascade import CascadeResult, run_cascade
from recon.engine.model import EvidenceKind, Group, Leg, RecordType, Role, Stage
from recon.engine.records import LedgerRecord, Records, record_from_fields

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


def generate(out: Path, difficulty: str, txns: int) -> GeneratedDay:
    args = [
        "--date", DAY.isoformat(), "--out", str(out), "--txns", str(txns), "--seed", "19",
        "--difficulty", difficulty, "--config-dir", str(CONFIG),
    ]  # fmt: skip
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


@pytest.fixture(scope="module", params=["normal", "hard"])
def day(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> GeneratedDay:
    return generate(tmp_path_factory.mktemp(request.param), request.param, txns=5_000)


@pytest.fixture(scope="module")
def hard_day(tmp_path_factory: pytest.TempPathFactory) -> GeneratedDay:
    return generate(tmp_path_factory.mktemp("hard"), "hard", txns=2_000)


def principals(group: Group) -> frozenset[str]:
    return frozenset(m.natural_key for m in group.members if m.role is Role.PRINCIPAL)


def false_matches(result: CascadeResult, day: GeneratedDay) -> list[tuple[str, list[str]]]:
    pairs, disagreeing = day.pairs, day.disagreeing
    return [
        (g.stage.value, sorted(principals(g)))
        for g in result.groups
        if principals(g) not in pairs or principals(g) & disagreeing
    ]


def matched_keys(result: CascadeResult) -> set[str]:
    return {m.natural_key for g in result.groups for m in g.members}


# --- the phase's exit criteria ---------------------------------------------------------


def test_at_least_90_percent_of_ledger_rows_are_matched(day: GeneratedDay) -> None:
    result = run_cascade(day.records, RULES)
    ledger = [r.natural_key for r in day.records.ledger]
    rate_bps = len(matched_keys(result) & set(ledger)) * 10_000 // len(ledger)
    assert rate_bps >= 9_000, f"matched {rate_bps / 100}% of ledger rows"


def test_there_are_no_false_matches(day: GeneratedDay) -> None:
    result = run_cascade(day.records, RULES)
    assert result.groups
    assert false_matches(result, day) == []


def ambiguous_keys(result: CascadeResult) -> set[str]:
    return {
        key
        for e in result.evidence
        if e.kind is EvidenceKind.AMBIGUOUS_CANDIDATES
        for key in (*e.subjects, *e.candidates)
    }


def test_every_clean_labelled_pair_is_matched_or_refused_as_ambiguous(day: GeneratedDay) -> None:
    # A pair whose reference was damaged can only be found on amount and date.
    # When another candidate sits inside the same band, refusing is correct.
    result = run_cascade(day.records, RULES)
    matched = {principals(g) for g in result.groups}
    unexplained = sorted(
        sorted(pair) for pair in day.clean_pairs() - matched if not pair & ambiguous_keys(result)
    )
    assert unexplained == []


def test_both_legs_are_matched(day: GeneratedDay) -> None:
    result = run_cascade(day.records, RULES)
    legs = Counter(g.leg for g in result.groups)
    assert legs[Leg.LEDGER_GATEWAY] > 0
    assert legs[Leg.PAYOUT_BANK] > 0


def test_exact_groups_carry_the_reported_fee_and_tax(day: GeneratedDay) -> None:
    gateway = {g.natural_key: g for g in day.records.gateway}
    result = run_cascade(day.records, RULES)
    exact = [g for g in result.groups if g.leg is Leg.LEDGER_GATEWAY and g.stage is Stage.EXACT]
    assert exact
    for group in exact:
        parts = {
            m.role: m.allocated_minor
            for m in group.members
            if m.record_type is RecordType.GATEWAY_TXN
        }
        (key,) = {m.natural_key for m in group.members if m.record_type is RecordType.GATEWAY_TXN}
        assert parts[Role.FEE] == gateway[key].fee_minor
        assert parts[Role.TAX] == gateway[key].tax_minor


# --- the tolerance stage on generated data ------------------------------------------------


def without_ids(records: Records, keys: set[str]) -> Records:
    ledger = tuple(
        dataclasses.replace(r, gateway_ref=None) if r.natural_key in keys else r
        for r in records.ledger
    )
    return dataclasses.replace(records, ledger=ledger)


def test_records_whose_ids_are_missing_are_matched_by_tolerance(day: GeneratedDay) -> None:
    clean = sorted(key for pair in day.clean_pairs() for key in pair if key.startswith("ledger:"))
    stripped = set(clean[:25])
    result = run_cascade(without_ids(day.records, stripped), RULES)
    assert false_matches(result, day) == []

    tolerance = {k for g in result.groups if g.stage is Stage.TOLERANCE for k in principals(g)}
    ambiguous = ambiguous_keys(result)
    # A row paid in another currency has no amount comparable without a conversion.
    foreign = {r.natural_key for r in day.records.ledger if r.currency != RULES.rule_set.currency}
    # Each stripped row is matched to its true counterpart, or refused for a
    # stated reason: two stripped rows close enough in amount to share both
    # candidates are ambiguous, and that is the correct answer.
    assert stripped - tolerance <= ambiguous | foreign
    assert len(stripped & tolerance) >= 20


def test_identical_amounts_on_the_same_date_produce_no_tolerance_match(
    hard_day: GeneratedDay,
) -> None:
    # The hard day has a run of captures sharing one gross on one date. With
    # their ids gone, each has several equally good candidates.
    same: dict[tuple[int, date], list[LedgerRecord]] = {}
    for record in hard_day.records.ledger:
        same.setdefault((record.amount_minor, record.occurred_at.date()), []).append(record)
    run = max(same.values(), key=len)
    assert len(run) >= 2
    stripped = {r.natural_key for r in run[:2]}

    result = run_cascade(without_ids(hard_day.records, stripped), RULES)
    assert not stripped & matched_keys(result)
    ambiguous = [e for e in result.evidence if e.kind is EvidenceKind.AMBIGUOUS_CANDIDATES]
    assert stripped <= {k for e in ambiguous for k in (*e.subjects, *e.candidates)}
    assert false_matches(result, hard_day) == []


# --- damaged references: stage 2 end to end, with nothing stripped by the test -------------


def damaged(day: GeneratedDay, *kinds: str) -> dict[str, str]:
    """{ledger key: true gateway key} for damaged references of these kinds."""
    return {d["subject"]: d["counterpart"] for d in day.labels["ref_damage"] if d["kind"] in kinds}


def test_the_tolerance_stage_matches_damaged_references_on_a_hard_day(
    hard_day: GeneratedDay,
) -> None:
    unlinkable = damaged(hard_day, "missing", "truncated")
    assert unlinkable
    result = run_cascade(hard_day.records, RULES)
    assert false_matches(result, hard_day) == []

    tolerance = [g for g in result.groups if g.stage is Stage.TOLERANCE]
    assert tolerance
    # Every tolerance group is a damaged row and its true counterpart.
    found = {frozenset(principals(g)) for g in tolerance if g.leg is Leg.LEDGER_GATEWAY}
    assert found <= {frozenset(pair) for pair in unlinkable.items()}
    # And every damaged row is matched that way, or refused as ambiguous.
    refused = set(unlinkable) - {k for pair in found for k in pair}
    assert refused <= ambiguous_keys(result)
    assert len(found) * 10 >= len(unlinkable) * 9


def test_case_mangled_references_still_match_exactly(hard_day: GeneratedDay) -> None:
    # Ingest case-folds identifiers (FR-10), so case is no obstacle to stage 1.
    mangled = damaged(hard_day, "case_mangled")
    assert mangled
    result = run_cascade(hard_day.records, RULES)
    exact = {principals(g) for g in result.groups if g.stage is Stage.EXACT}
    assert {frozenset(pair) for pair in mangled.items()} <= exact


# --- determinism ---------------------------------------------------------------------------


def shuffled(records: Records, seed: int) -> Records:
    rng = random.Random(seed)  # noqa: S311 -- a reproducible shuffle

    def mix(items: tuple[Any, ...]) -> tuple[Any, ...]:
        out = list(items)
        rng.shuffle(out)
        return tuple(out)

    return Records(
        ledger=mix(records.ledger),
        gateway=mix(records.gateway),
        payouts=mix(records.payouts),
        bank=mix(records.bank),
    )


def test_running_twice_gives_identical_group_fingerprints(day: GeneratedDay) -> None:
    first = run_cascade(day.records, RULES)
    second = run_cascade(day.records, RULES)
    assert [g.fingerprint for g in first.groups] == [g.fingerprint for g in second.groups]
    assert first == second


def test_row_order_does_not_change_the_result(day: GeneratedDay) -> None:
    first = run_cascade(day.records, RULES)
    for seed in (1, 2):
        assert run_cascade(shuffled(day.records, seed), RULES) == first


def test_fingerprints_are_unique(day: GeneratedDay) -> None:
    fingerprints = [g.fingerprint for g in run_cascade(day.records, RULES).groups]
    assert len(fingerprints) == len(set(fingerprints))
