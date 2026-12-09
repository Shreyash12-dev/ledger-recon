"""The ``recon match`` command, run against the test database.

The printed figures are checked against what the run stored, not against
themselves: groups and members are counted straight from match_group and
match_member.
"""

from __future__ import annotations

import re
from pathlib import Path

import gen_synthetic as gen
import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session
from typer.testing import CliRunner, Result

from recon.cli import app
from recon.db.models import CANONICAL_MODELS, LedgerEntry, MatchGroupRow, MatchMemberRow, ReconRun
from recon.money import format_amount, format_percent, share_bps

CONFIG = Path(__file__).resolve().parents[2] / "config"
DATE = "2026-12-01"


@pytest.fixture
def cli_db(db: Engine, monkeypatch: pytest.MonkeyPatch) -> Engine:
    """Point the command at the test database; .env never overrides a set variable."""
    monkeypatch.setenv("DATABASE_URL", db.url.render_as_string(hide_password=False))
    monkeypatch.setenv("COLUMNS", "200")
    return db


@pytest.fixture
def ingested(cli_db: Engine, tmp_path: Path) -> Engine:
    out = tmp_path / "day"
    args = [
        "--date", DATE, "--out", str(out), "--txns", "300", "--seed", "3",
        "--difficulty", "normal", "--config-dir", str(CONFIG),
    ]  # fmt: skip
    generated = CliRunner().invoke(gen.app, args)
    assert generated.exit_code == 0, (generated.output, generated.exception)
    result = CliRunner().invoke(
        app, ["ingest", str(out), "--date", DATE, "--config-dir", str(CONFIG)]
    )
    assert result.exit_code == 0, result.output
    return cli_db


def match(business_date: str = DATE) -> Result:
    return CliRunner().invoke(app, ["match", "--date", business_date, "--config-dir", str(CONFIG)])


def stage_rows(output: str) -> dict[tuple[str, str], tuple[int, int]]:
    """{(leg, stage): (groups, records)} from the per-stage table."""
    rows = {}
    for line in output.splitlines():
        found = re.fullmatch(
            r"\s*(ledger_gateway|payout_bank|gateway_payout)\s+(\w+)\s+([\d,]+)\s+([\d,]+)\s*", line
        )
        if found:
            leg, stage, groups, records = found.groups()
            rows[leg, stage] = (int(groups.replace(",", "")), int(records.replace(",", "")))
    return rows


def total(output: str, label: str) -> str:
    """The value printed beside ``label`` in the totals table."""
    for line in output.splitlines():
        if line.strip().startswith(label):
            return line.strip().removeprefix(label).strip()
    raise AssertionError(f"{label!r} not in output:\n{output}")


def counted(engine: Engine) -> dict[tuple[str, str], tuple[int, int]]:
    with Session(engine) as session:
        rows = session.execute(
            select(
                MatchGroupRow.leg,
                MatchGroupRow.stage,
                func.count(func.distinct(MatchGroupRow.id)),
                func.count(func.distinct(MatchMemberRow.natural_key)),
            )
            .join(MatchMemberRow, MatchMemberRow.group_id == MatchGroupRow.id)
            .group_by(MatchGroupRow.leg, MatchGroupRow.stage)
        ).all()
    return {(leg, stage): (groups, records) for leg, stage, groups, records in rows}


def test_it_prints_groups_and_records_per_stage(ingested: Engine) -> None:
    result = match()
    assert result.exit_code == 0, result.output
    rows = stage_rows(result.output)
    # Every leg and stage is listed, an empty one as zeros.
    assert set(rows) == {
        ("ledger_gateway", "exact"), ("ledger_gateway", "tolerance"),
        ("payout_bank", "exact"), ("payout_bank", "tolerance"), ("payout_bank", "grouping"),
        ("gateway_payout", "grouping"),
    }  # fmt: skip
    stored = counted(ingested)
    assert {k: v for k, v in rows.items() if v != (0, 0)} == stored
    assert rows["ledger_gateway", "exact"][0] > 0


def test_it_prints_totals_and_rates_that_agree_with_the_database(ingested: Engine) -> None:
    result = match()
    assert result.exit_code == 0, result.output
    with Session(ingested) as session:
        records = sum(
            session.scalar(select(func.count()).select_from(model)) or 0
            for model in CANONICAL_MODELS.values()
        )
        matched = session.scalar(select(func.count(func.distinct(MatchMemberRow.natural_key))))
        ledger = session.execute(select(LedgerEntry.natural_key, LedgerEntry.amount_minor,
                                        LedgerEntry.currency)).all()  # fmt: skip
        matched_keys = set(session.scalars(select(MatchMemberRow.natural_key)))
    assert matched
    assert total(result.output, "Records matched") == f"{matched:,}"
    assert total(result.output, "Records unmatched") == f"{records - matched:,}"

    ledger_matched = sum(key in matched_keys for key, _, _ in ledger)
    assert total(result.output, "Match rate by count") == (
        f"{format_percent(share_bps(ledger_matched, len(ledger)))} "
        f"of ledger rows ({ledger_matched:,} of {len(ledger):,})"
    )
    inr = [(key, abs(amount)) for key, amount, currency in ledger if currency == "INR"]
    value = sum(amount for _, amount in inr)
    value_matched = sum(amount for key, amount in inr if key in matched_keys)
    assert (
        f"{format_percent(share_bps(value_matched, value))} of ledger INR "
        f"({format_amount(value_matched, 100)} of {format_amount(value, 100)})"
    ) in result.output


def test_a_second_match_is_a_no_op_with_the_same_summary(ingested: Engine) -> None:
    first, second = match(), match()
    assert second.exit_code == 0, second.output
    assert "no-op" in second.output
    assert stage_rows(second.output) == stage_rows(first.output)
    assert total(second.output, "Match rate by count") == total(first.output, "Match rate by count")
    with Session(ingested) as session:
        assert session.scalar(select(func.count()).select_from(ReconRun)) == 1


def test_nothing_is_cut_off_at_80_columns(
    ingested: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    result = match()
    assert result.exit_code == 0, result.output
    assert "…" not in result.output
    assert len(stage_rows(result.output)) == 6
    for label in (
        "Records matched",
        "Records unmatched",
        "Match rate by count",
        "Match rate by value",
    ):
        assert label in result.output


def test_a_date_with_nothing_ingested_exits_non_zero(ingested: Engine) -> None:
    result = match("2026-12-02")
    assert result.exit_code == 1
    assert "nothing ingested for 2026-12-02" in result.output
    with Session(ingested) as session:
        assert session.scalar(select(func.count()).select_from(ReconRun)) == 0


@pytest.mark.parametrize("bad_date", ["01/12/2026", "2026-13-01"])
def test_a_bad_date_is_a_usage_error(cli_db: Engine, bad_date: str) -> None:
    result = match(bad_date)
    assert result.exit_code == 2
    assert "--date" in result.output


def test_an_unreachable_database_exits_non_zero_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+psycopg://recon:s3cretpw@127.0.0.1:1/recon?connect_timeout=2"
    )
    result = match()
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "error:" in result.output
    assert "s3cretpw" not in result.output
