"""A matching run against Postgres: recon_run, match_group and match_member."""

from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path

import gen_synthetic as gen
import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from recon.adapters.mapping import load_currencies, load_mapping
from recon.db.models import (
    GatewayTxn,
    LedgerEntry,
    MatchGroupRow,
    MatchMemberRow,
    ReconRun,
)
from recon.engine.cascade import run_cascade
from recon.rules.loader import config_hash, load_rule_set
from recon.run.ingest import ingest_file
from recon.run.match import load_records, run_matching

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config"
RULES = load_rule_set(CONFIG / "gateways" / "razorpay.yaml", CONFIG)
CURRENCIES = load_currencies(CONFIG / "currencies.yaml")
DAY = date(2026, 12, 1)
SOURCES = {
    "ledger.csv": "ledger.yaml",
    "gateway_txn.csv": "gateway_txn.yaml",
    "gateway_payout.csv": "gateway_payout.yaml",
    "bank.csv": "bank_hdfc.yaml",
}


@pytest.fixture(scope="module")
def day_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("day")
    args = [
        "--date", DAY.isoformat(), "--out", str(out), "--txns", "600", "--seed", "23",
        "--difficulty", "normal", "--config-dir", str(CONFIG),
    ]  # fmt: skip
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    return out


@pytest.fixture
def ingested(db: Engine, day_dir: Path) -> Engine:
    for filename, mapping in SOURCES.items():
        ingest_file(db, day_dir / filename, load_mapping(CONFIG / "mappings" / mapping),
                    CURRENCIES, DAY)  # fmt: skip
    return db


def publish_rules(engine: Engine) -> None:
    from recon.db.rule_store import DbRuleSetStore  # noqa: PLC0415
    from recon.rules.loader import publish  # noqa: PLC0415

    with Session(engine) as session, session.begin():
        publish(RULES, DbRuleSetStore(session))


def test_a_run_stores_its_groups_and_members(ingested: Engine) -> None:
    publish_rules(ingested)
    result = run_matching(ingested, DAY, RULES)
    assert result.created
    with Session(ingested) as session:
        run = session.get_one(ReconRun, result.run_id)
        assert run.status == "complete"
        assert run.config_hash == config_hash(RULES)
        assert run.rule_set_id == RULES.rule_set.id
        assert run.rule_version == RULES.rule_set.version
        assert run.finished_at is not None
        groups = session.scalars(select(MatchGroupRow)).all()
        assert len(groups) == result.groups > 0
        assert {g.run_id for g in groups} == {run.id}
        assert {g.rule_version for g in groups} == {RULES.rule_set.version}
        assert Counter(g.stage for g in groups)["exact"] > 0
        assert all(0 <= g.confidence_permille <= 1_000 for g in groups)
        assert run.stats is not None
        assert run.stats["groups"] == len(groups)


def test_stored_groups_are_the_engine_groups(ingested: Engine) -> None:
    publish_rules(ingested)
    run_matching(ingested, DAY, RULES)
    expected = run_cascade(load_records(ingested, DAY), RULES)
    with Session(ingested) as session:
        stored = set(session.scalars(select(MatchGroupRow.fingerprint)))
        assert stored == {g.fingerprint for g in expected.groups}
        members = session.execute(
            select(
                MatchGroupRow.fingerprint,
                MatchMemberRow.natural_key,
                MatchMemberRow.role,
                MatchMemberRow.allocated_minor,
            ).join(MatchGroupRow, MatchGroupRow.id == MatchMemberRow.group_id)
        ).all()
    assert set(members) == {
        (g.fingerprint, m.natural_key, m.role.value, m.allocated_minor)
        for g in expected.groups
        for m in g.members
    }


def test_members_point_at_the_record_with_that_natural_key(ingested: Engine) -> None:
    publish_rules(ingested)
    run_matching(ingested, DAY, RULES)
    with Session(ingested) as session:
        for model, record_type in ((LedgerEntry, "ledger"), (GatewayTxn, "gateway_txn")):
            wrong = session.scalar(
                select(func.count())
                .select_from(MatchMemberRow)
                .join(model, model.id == MatchMemberRow.record_id)
                .where(MatchMemberRow.record_type == record_type)
                .where(model.natural_key != MatchMemberRow.natural_key)
            )
            assert wrong == 0


def test_the_same_run_twice_is_a_no_op(ingested: Engine) -> None:
    publish_rules(ingested)
    first = run_matching(ingested, DAY, RULES)
    second = run_matching(ingested, DAY, RULES)
    assert not second.created
    assert second.run_id == first.run_id
    assert str(first.run_id) in second.message
    with Session(ingested) as session:
        assert session.scalar(select(func.count()).select_from(ReconRun)) == 1
        assert session.scalar(select(func.count()).select_from(MatchGroupRow)) == first.groups


def test_identical_input_gives_identical_fingerprints_across_databases(
    ingested: Engine, day_dir: Path, wipe: object
) -> None:
    publish_rules(ingested)
    run_matching(ingested, DAY, RULES)
    with Session(ingested) as session:
        first = sorted(session.scalars(select(MatchGroupRow.fingerprint)))
    wipe()  # type: ignore[operator]
    for filename, mapping in reversed(SOURCES.items()):  # a different ingest order
        ingest_file(ingested, day_dir / filename, load_mapping(CONFIG / "mappings" / mapping),
                    CURRENCIES, DAY)  # fmt: skip
    publish_rules(ingested)
    run_matching(ingested, DAY, RULES)
    with Session(ingested) as session:
        assert sorted(session.scalars(select(MatchGroupRow.fingerprint))) == first


def test_a_run_refuses_rules_that_were_never_published(ingested: Engine) -> None:
    # The foreign key to rule_set is what stops it.
    with pytest.raises(Exception, match="rule_set"):
        run_matching(ingested, DAY, RULES)


def test_no_money_column_is_a_float(migrated_engine: Engine) -> None:
    with migrated_engine.connect() as connection:
        types = connection.execute(
            text(
                "select table_name, column_name, data_type from information_schema.columns "
                "where table_name in ('recon_run', 'match_group', 'match_member')"
            )
        ).all()
    assert types
    assert not [t for t in types if t.data_type in ("real", "double precision")]
    by_column = {(t.table_name, t.column_name): t.data_type for t in types}
    assert by_column[("match_member", "allocated_minor")] == "bigint"
    assert by_column[("match_group", "residual_minor")] == "bigint"
    assert by_column[("match_group", "confidence")] == "numeric"
