"""The ``recon ingest`` command, run against the test database."""

from importlib.metadata import entry_points
from pathlib import Path

import gen_synthetic as gen
import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session
from typer.testing import CliRunner, Result

from recon.cli import app
from recon.db.models import CANONICAL_MODELS, QuarantinedRow, SourceFile

CONFIG = Path(__file__).resolve().parents[2] / "config"
FILES = ("ledger.csv", "gateway_txn.csv", "gateway_payout.csv", "bank.csv")
COLUMNS = ("status", "parsed", "quarantined", "inserted", "updated", "repeat")


@pytest.fixture
def cli_db(db: Engine, monkeypatch: pytest.MonkeyPatch) -> Engine:
    """Point the command at the test database; .env never overrides a set variable."""
    monkeypatch.setenv("DATABASE_URL", db.url.render_as_string(hide_password=False))
    monkeypatch.setenv("COLUMNS", "200")
    return db


@pytest.fixture
def day(tmp_path: Path) -> Path:
    out = tmp_path / "day"
    args = [
        "--date", "2026-12-01", "--out", str(out), "--txns", "200", "--seed", "3",
        "--difficulty", "easy", "--config-dir", str(CONFIG),
    ]  # fmt: skip
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    return out


def run(directory: Path, business_date: str = "2026-12-01") -> Result:
    args = ["ingest", str(directory), "--date", business_date, "--config-dir", str(CONFIG)]
    return CliRunner().invoke(app, args)


def table(result: Result) -> dict[str, dict[str, str]]:
    """The summary table, as {file: {column: text}}."""
    found = {}
    for line in result.output.splitlines():
        cells = line.split()
        if cells and cells[0] in FILES:
            found[cells[0]] = dict(zip(COLUMNS, cells[1:], strict=True))
    return found


def data_rows(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines()) - 1


def totals(engine: Engine) -> dict[str, tuple[int, int]]:
    """(records, sum of revisions) per source: both are unchanged by a true no-op."""
    with Session(engine) as session:
        return {
            source: session.execute(
                select(func.count(), func.coalesce(func.sum(model.revision), 0))
            ).one()._tuple()
            for source, model in CANONICAL_MODELS.items()
        }  # fmt: skip


def test_first_ingest_reports_every_file(cli_db: Engine, day: Path) -> None:
    result = run(day)
    assert result.exit_code == 0, result.output
    rows = table(result)
    assert list(rows) == list(FILES)
    for name in FILES:
        size = str(data_rows(day / name))
        assert rows[name] == {
            "status": "parsed", "parsed": size, "quarantined": "0", "inserted": size,
            "updated": "0", "repeat": "no",
        }  # fmt: skip


def test_second_run_is_all_repeats_and_changes_nothing(cli_db: Engine, day: Path) -> None:
    assert run(day).exit_code == 0
    before = totals(cli_db)
    result = run(day)
    assert result.exit_code == 0, result.output
    for number, name in enumerate(FILES, start=1):
        assert table(result)[name] == {
            "status": "duplicate", "parsed": "0", "quarantined": "0", "inserted": "0",
            "updated": "0", "repeat": "yes",
        }  # fmt: skip
        assert f"{name}: no-op, identical to file {number}" in result.output
    assert totals(cli_db) == before


def test_nothing_is_cut_off_at_80_columns(
    cli_db: Engine, day: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    first, second = run(day), run(day)
    for result, status in ((first, "parsed"), (second, "duplicate")):
        assert "…" not in result.output
        for heading in ("File", "Status", "Parsed", "Quarantined", "Inserted", "Updated", "Repeat"):
            assert heading in result.output
        assert [row["status"] for row in table(result).values()] == [status] * len(FILES)


def test_a_changed_file_shows_updates_and_quarantined_rows(cli_db: Engine, day: Path) -> None:
    assert run(day).exit_code == 0
    bank = day / "bank.csv"
    size = data_rows(bank)
    bank.write_bytes(bank.read_bytes() + b"extra_1,,not-money,x,2026-12-03\n")
    result = run(day)
    assert result.exit_code == 0, result.output  # quarantine is not a failure
    assert table(result)["bank.csv"] == {
        "status": "partial", "parsed": str(size), "quarantined": "1", "inserted": "0",
        "updated": str(size), "repeat": "no",
    }  # fmt: skip
    assert table(result)["ledger.csv"]["status"] == "duplicate"
    assert "see quarantined_row where file_id = 5" in result.output
    with Session(cli_db) as session:
        assert session.scalar(select(func.count()).select_from(QuarantinedRow)) == 1


def test_a_failed_file_exits_non_zero_after_trying_the_others(cli_db: Engine, day: Path) -> None:
    ledger = day / "ledger.csv"
    ledger.write_bytes(ledger.read_bytes().replace(b",amount,", b",amt,", 1))
    result = run(day)
    assert result.exit_code == 1
    assert table(result)["ledger.csv"]["status"] == "failed"
    assert "missing required column(s): amount" in result.output
    assert table(result)["bank.csv"]["status"] == "parsed"


def test_a_missing_file_ingests_nothing(cli_db: Engine, day: Path) -> None:
    (day / "bank.csv").unlink()
    result = run(day)
    assert result.exit_code == 1
    assert "bank.csv" in result.output
    assert "Nothing was ingested" in result.output
    with Session(cli_db) as session:
        assert session.scalar(select(func.count()).select_from(SourceFile)) == 0


@pytest.mark.parametrize("bad_date", ["01/12/2026", "2026-13-01", "today"])
def test_a_bad_date_is_a_usage_error(cli_db: Engine, day: Path, bad_date: str) -> None:
    result = run(day, bad_date)
    assert result.exit_code == 2
    assert "--date" in result.output


def test_a_missing_directory_is_a_usage_error(cli_db: Engine, tmp_path: Path) -> None:
    assert run(tmp_path / "nowhere").exit_code == 2


def test_an_unreachable_database_exits_non_zero_without_a_traceback(
    day: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+psycopg://recon:s3cretpw@127.0.0.1:1/recon?connect_timeout=2"
    )
    result = run(day)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "error: ledger.csv:" in result.output
    assert "s3cretpw" not in result.output


def test_the_script_is_registered() -> None:
    [script] = entry_points(group="console_scripts", name="recon")
    assert script.value == "recon.cli:app"
    assert script.load() is app
