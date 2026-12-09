"""Ingest against a real Postgres, using files from the Phase 1 generator."""

import csv
import hashlib
import json
import random
from collections import Counter
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import gen_synthetic as gen
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from recon.adapters.mapping import SourceMapping, load_currencies, load_mapping
from recon.clock import to_utc
from recon.db.models import (
    CANONICAL_MODELS,
    AuditEvent,
    BankLine,
    Base,
    GatewayTxn,
    LedgerEntry,
    QuarantinedRow,
    SourceFile,
)
from recon.money import parse_amount
from recon.run.ingest import IngestResult, Outcome, ingest_file

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config"
CURRENCIES = load_currencies(CONFIG / "currencies.yaml")
SOURCES = {
    "ledger": ("ledger.csv", "ledger.yaml"),
    "gateway_txn": ("gateway_txn.csv", "gateway_txn.yaml"),
    "gateway_payout": ("gateway_payout.csv", "gateway_payout.yaml"),
    "bank": ("bank.csv", "bank_hdfc.yaml"),
}
MAPPINGS: dict[str, SourceMapping] = {
    source: load_mapping(CONFIG / "mappings" / mapping) for source, (_, mapping) in SOURCES.items()
}
DAY = date(2026, 12, 1)


def generate(out: Path, day: date = DAY, difficulty: str = "easy", txns: int = 200) -> Path:
    args = [
        "--date", day.isoformat(), "--out", str(out), "--txns", str(txns), "--seed", "7",
        "--difficulty", difficulty, "--config-dir", str(CONFIG),
    ]  # fmt: skip
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    return out


@pytest.fixture(scope="module")
def day_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return generate(tmp_path_factory.mktemp("day"))


def ingest(engine: Engine, source: str, path: Path, day: date = DAY) -> IngestResult:
    return ingest_file(engine, path, MAPPINGS[source], CURRENCIES, day)


def ingest_day(engine: Engine, folder: Path) -> dict[str, IngestResult]:
    return {s: ingest(engine, s, folder / name) for s, (name, _) in SOURCES.items()}


def csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def snapshot(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table, in primary-key order, without the ingest clock."""
    with engine.connect() as connection:
        return {
            table.name: [
                tuple(row)
                for row in connection.execute(
                    select(*(c for c in table.columns if c.name != "ingested_at")).order_by(
                        *table.primary_key.columns
                    )
                )
            ]
            for table in Base.metadata.sorted_tables
        }


def count(engine: Engine, model: type[Base]) -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


# --- schema ------------------------------------------------------------------


def test_models_and_migrations_agree(db: Engine) -> None:
    with db.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_no_float_columns_and_every_amount_is_bigint(db: Engine) -> None:
    with db.connect() as connection:
        columns = connection.execute(
            text(
                "select table_name, column_name, data_type from information_schema.columns "
                "where table_schema = 'public'"
            )
        ).all()
    # match_group.confidence is numeric(4,3) by the data model: a score, not an
    # amount. Every other column stays clear of non-integer types.
    inexact = [c for c in columns if c.data_type in {"real", "double precision", "numeric"}]
    assert [(c.table_name, c.column_name) for c in inexact] == [("match_group", "confidence")]
    amounts = [c for c in columns if c.column_name.endswith(("_minor", "_bps"))]
    assert amounts
    assert all(c.data_type == "bigint" for c in amounts)


# --- a whole day -------------------------------------------------------------


def test_a_generated_day_ingests_completely(db: Engine, day_dir: Path) -> None:
    results = ingest_day(db, day_dir)
    for source, (name, _) in SOURCES.items():
        expected = len(csv_rows(day_dir / name))
        assert results[source].outcome is Outcome.PARSED, results[source].message
        assert results[source].inserted == expected
        assert count(db, CANONICAL_MODELS[source]) == expected
    assert count(db, QuarantinedRow) == 0
    with Session(db) as session:
        for record in session.scalars(select(SourceFile)):
            path = day_dir / record.filename
            assert record.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
            assert record.byte_size == path.stat().st_size
            assert record.row_count == len(csv_rows(path))
            assert record.business_date == DAY


def test_every_labelled_record_is_findable_by_its_natural_key(db: Engine, tmp_path: Path) -> None:
    folder = generate(tmp_path, difficulty="hard", txns=1200)
    assert all(r.outcome is Outcome.PARSED for r in ingest_day(db, folder).values())
    with Session(db) as session:
        stored = {
            key
            for model in CANONICAL_MODELS.values()
            for key in session.scalars(select(model.natural_key))
        }
    anomalies = json.loads((folder / "labels.json").read_text(encoding="utf-8"))["anomalies"]
    subjects = {key for anomaly in anomalies for key in anomaly["subjects"]}
    assert subjects <= stored


def test_values_are_normalised_and_the_source_row_is_kept(db: Engine, tmp_path: Path) -> None:
    folder = generate(tmp_path, difficulty="hard", txns=1200)
    ingest_day(db, folder)
    ledger = {row["entry_id"]: row for row in csv_rows(folder / "ledger.csv")}
    gateway = {row["payment_id"]: row for row in csv_rows(folder / "gateway_txn.csv")}
    bank = {row["stmt_ref"]: row for row in csv_rows(folder / "bank.csv")}
    with Session(db) as session:
        for entry in session.scalars(select(LedgerEntry)):
            source = ledger[entry.external_id]
            assert entry.natural_key == f"ledger:internal:{entry.external_id}"
            assert entry.amount_minor == parse_amount(source["amount"], 100)
            assert entry.occurred_tz == source["tz"] == "Asia/Kolkata"
            assert entry.occurred_at == to_utc(source["occurred_at_local"], source["tz"])
            assert entry.raw == source
        international = list(
            session.scalars(select(GatewayTxn).where(GatewayTxn.scope == "international"))
        )
        assert international
        for txn in international:
            source = gateway[txn.payment_id]
            assert (txn.currency, txn.settle_currency) == ("USD", "INR")
            assert txn.conv_rate_bps == 884_000
            assert txn.net_minor == parse_amount(source["net"], 100)
            assert txn.raw["_source_tz"]["captured_at"] == "UTC"
        lines = session.scalars(select(BankLine))
        narrations = {line.statement_ref: line.narration for line in lines}
    # The hard day's narration has a comma, a quote and a newline in one field.
    tricky = {ref: row["narration"] for ref, row in bank.items() if "\n" in row["narration"]}
    assert tricky
    assert all(narrations[ref] == value for ref, value in tricky.items())


# --- idempotency -------------------------------------------------------------


def test_the_identical_file_again_is_a_no_op(db: Engine, day_dir: Path, tmp_path: Path) -> None:
    first = ingest_day(db, day_dir)
    before = snapshot(db)
    for source, (name, _) in SOURCES.items():
        again = ingest(db, source, day_dir / name)
        assert again.outcome is Outcome.DUPLICATE
        assert again.file_id == first[source].file_id
        assert name in again.message
    # The same bytes under another name are the same file.
    renamed = tmp_path / "renamed.csv"
    renamed.write_bytes((day_dir / "ledger.csv").read_bytes())
    again = ingest(db, "ledger", renamed)
    assert again.outcome is Outcome.DUPLICATE
    assert "ledger.csv" in again.message
    assert snapshot(db) == before
    assert count(db, SourceFile) == len(SOURCES)


def test_changed_content_under_the_same_name_is_a_new_file(
    db: Engine, day_dir: Path, tmp_path: Path
) -> None:
    original = ingest(db, "ledger", day_dir / "ledger.csv")
    changed = tmp_path / "ledger.csv"
    changed.write_bytes((day_dir / "ledger.csv").read_bytes().replace(b"\n", b"\r\n"))
    result = ingest(db, "ledger", changed)
    assert result.outcome is Outcome.PARSED
    assert result.file_id != original.file_id
    assert (result.inserted, result.updated) == (0, original.inserted)


def concatenate(out: Path, parts: list[Path]) -> Path:
    bodies = [part.read_bytes().split(b"\n", 1) for part in parts]
    out.write_bytes(bodies[0][0] + b"\n" + b"".join(body for _, body in bodies))
    return out


@pytest.mark.parametrize("source", list(SOURCES))
def test_overlapping_windows_do_not_duplicate_records(
    db: Engine, tmp_path: Path, source: str
) -> None:
    name = SOURCES[source][0]
    first, middle, last = (
        generate(tmp_path / str(day), date(2026, 12, day)) / name for day in (1, 2, 3)
    )
    a = ingest(db, source, concatenate(tmp_path / "a.csv", [first, middle]), date(2026, 12, 2))
    b = ingest(db, source, concatenate(tmp_path / "b.csv", [middle, last]), date(2026, 12, 3))
    sizes = [len(csv_rows(path)) for path in (first, middle, last)]
    assert (a.inserted, a.updated) == (sizes[0] + sizes[1], 0)
    assert (b.inserted, b.updated) == (sizes[2], sizes[1])

    model = CANONICAL_MODELS[source]
    with Session(db) as session:
        records = list(session.scalars(select(model)))
    assert len(records) == sum(sizes)
    assert len({r.natural_key for r in records}) == len(records)
    history = Counter((r.revision, r.first_file_id, r.last_file_id) for r in records)
    assert history == {
        (1, a.file_id, a.file_id): sizes[0],
        (2, a.file_id, b.file_id): sizes[1],  # the overlapping day
        (1, b.file_id, b.file_id): sizes[2],
    }


def test_shuffling_row_order_changes_nothing(
    db: Engine, wipe: Callable[[], None], day_dir: Path, tmp_path: Path
) -> None:
    ingest_day(db, day_dir)
    original = snapshot(db)
    wipe()
    for source, (name, _) in SOURCES.items():
        header, *rows = (day_dir / name).read_bytes().splitlines(keepends=True)
        random.Random(1).shuffle(rows)  # noqa: S311 -- a reproducible shuffle
        shuffled = tmp_path / name
        shuffled.write_bytes(header + b"".join(rows))
        assert ingest(db, source, shuffled).outcome is Outcome.PARSED
    after = snapshot(db)
    # A shuffled file has different bytes, so its own hash differs; all else is equal.
    for table, records in original.items():
        if table not in {"source_file", "audit_event"}:
            assert after[table] == records, table
    # The log records the time and the file's hash; everything else in it must agree.
    assert audit_trail(after) == audit_trail(original)


def audit_trail(tables: dict[str, list[tuple[Any, ...]]]) -> list[tuple[Any, ...]]:
    columns = [c.name for c in AuditEvent.__table__.columns]
    rows = [dict(zip(columns, row, strict=True)) for row in tables["audit_event"]]
    assert rows
    return [
        (
            row["seq"],
            row["actor"],
            row["actor_kind"],
            row["action"],
            row["run_id"],
            {k: v for k, v in row["payload"].items() if k != "sha256"},
        )
        for row in rows
    ]


# --- bad input ---------------------------------------------------------------


def test_three_corrupt_rows_are_quarantined_and_the_rest_ingested(
    db: Engine, day_dir: Path, tmp_path: Path
) -> None:
    lines = (day_dir / "ledger.csv").read_text(encoding="utf-8").splitlines()
    header = lines[0].split(",")

    def with_field(line: str, column: str, value: str) -> str:
        fields = line.split(",")
        fields[header.index(column)] = value
        return ",".join(fields)

    corrupt = {
        5: (with_field(lines[4], "amount", "12.345"), "amount_minor"),
        10: (lines[9] + ",extra", "expected 11 fields, found 12"),
        15: (with_field(lines[14], "occurred_at_local", "yesterday"), "occurred_at"),
    }
    for line_no, (replacement, _) in corrupt.items():
        lines[line_no - 1] = replacement
    path = tmp_path / "ledger.csv"
    path.write_bytes(("\n".join(lines) + "\n").encode())

    result = ingest(db, "ledger", path)
    assert result.outcome is Outcome.PARTIAL
    assert result.quarantined == 3
    assert result.inserted == len(lines) - 1 - 3
    assert count(db, LedgerEntry) == len(lines) - 1 - 3
    with Session(db) as session:
        bad = list(session.scalars(select(QuarantinedRow).order_by(QuarantinedRow.line_no)))
        record = session.get_one(SourceFile, result.file_id)
        assert (record.status, record.row_count) == ("partial", len(lines) - 1)
    assert [(b.line_no, b.raw) for b in bad] == [(n, corrupt[n][0]) for n in (5, 10, 15)]
    for row in bad:
        assert corrupt[row.line_no][1] in row.reason


def test_a_missing_required_column_fails_the_whole_file(
    db: Engine, day_dir: Path, tmp_path: Path
) -> None:
    path = tmp_path / "ledger.csv"
    path.write_bytes((day_dir / "ledger.csv").read_bytes().replace(b",amount,", b",amt,", 1))
    result = ingest(db, "ledger", path)
    assert result.outcome is Outcome.FAILED
    assert "missing required column(s): amount" in result.message
    assert count(db, LedgerEntry) == 0
    with Session(db) as session:
        assert session.get_one(SourceFile, result.file_id).status == "failed"

    # Fixing the mapping and retrying the same bytes works: a failure is not "seen".
    fixed = MAPPINGS["ledger"].model_dump()
    for spec in fixed["fields"]:
        if spec["column"] == "amount":
            spec["column"] = "amt"
    retry = ingest_file(db, path, SourceMapping.model_validate(fixed), CURRENCIES, DAY)
    assert retry.outcome is Outcome.PARSED
    assert retry.file_id == result.file_id
    assert count(db, SourceFile) == 1


def test_a_natural_key_repeated_within_one_file_never_depends_on_order(
    db: Engine, wipe: Callable[[], None], tmp_path: Path
) -> None:
    header = "stmt_ref,utr,amount,narration,value_date"
    same = "s1,,10.00,x,2026-12-03"
    clash = ["s2,,10.00,x,2026-12-03", "S2 ,,11.00,x,2026-12-03"]  # one key after normalising
    for index, rows in enumerate(([same, same, *clash], [clash[1], same, clash[0], same])):
        wipe()
        path = tmp_path / f"bank{index}.csv"
        path.write_bytes(("\n".join([header, *rows]) + "\n").encode())
        result = ingest(db, "bank", path)
        assert (result.inserted, result.quarantined) == (1, 3)
        with Session(db) as session:
            assert [b.natural_key for b in session.scalars(select(BankLine))] == ["bank:hdfc:s1"]


def test_rows_differing_only_in_raw_text_keep_the_same_one_in_either_order(
    db: Engine, wipe: Callable[[], None], tmp_path: Path
) -> None:
    header = "stmt_ref,utr,amount,narration,value_date"
    twins = ["s1,,10.00,x,2026-12-03", "S1 ,,10.00,x,2026-12-03"]
    kept = []
    for index, rows in enumerate((twins, twins[::-1])):
        wipe()
        path = tmp_path / f"bank{index}.csv"
        path.write_bytes(("\n".join([header, *rows]) + "\n").encode())
        assert ingest(db, "bank", path).quarantined == 1
        with Session(db) as session:
            kept.append(session.scalars(select(BankLine)).one().raw["stmt_ref"])
    assert kept[0] == kept[1]
