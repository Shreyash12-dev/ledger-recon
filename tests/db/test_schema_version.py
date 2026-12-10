"""The schema the code runs against is the one the migrations build, and nothing else.

``recon match`` once failed in a real database on a check constraint because
that database had not been migrated to the head, while the tests, which always
migrate to the head, passed. These tests pin both halves of the fix:

* matching refuses to start on a database that is not at the migration head;
* every value the engine can write is allowed by the migrated schema, and the
  migrated schema agrees with the models, so a change to one without a
  migration for the other fails here.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from enum import StrEnum
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from recon.agent.contract import ProposedAction
from recon.audit.actions import Action, ActorKind
from recon.breaks.detect import Severity
from recon.breaks.lifecycle import BreakState
from recon.cli import app
from recon.db.models import Base, ReconRun
from recon.db.schema_version import (
    SchemaOutOfDateError,
    assert_schema_current,
    database_heads,
    migration_heads,
)
from recon.engine.model import Leg, RecordType, Role, Stage
from recon.rules.loader import load_rule_set
from recon.rules.schema import Cause
from recon.run.match import run_matching

CONFIG = Path(__file__).resolve().parents[2] / "config"
RULES = load_rule_set(CONFIG / "gateways" / "razorpay.yaml", CONFIG)
# The last revision before the gateway_payout leg existed.
BEFORE_GROUPING = "0004"


@pytest.fixture
def behind(db: Engine, alembic_cfg: Config) -> Iterator[Engine]:
    """The test database migrated back one step, and restored to the head afterwards."""
    command.downgrade(alembic_cfg, BEFORE_GROUPING)
    try:
        yield db
    finally:
        command.upgrade(alembic_cfg, "head")


def test_a_database_at_the_head_is_current(db: Engine) -> None:
    assert database_heads(db) == migration_heads()
    assert_schema_current(db)


def test_matching_refuses_a_database_behind_the_migrations(behind: Engine) -> None:
    (head,) = migration_heads()
    with pytest.raises(SchemaOutOfDateError, match=f"at {BEFORE_GROUPING}.*needs {head}"):
        run_matching(behind, date(2026, 12, 1), RULES)
    with Session(behind) as session:
        assert session.scalar(select(func.count()).select_from(ReconRun)) == 0


def test_recon_match_refuses_and_says_how_to_fix_it(
    behind: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", behind.url.render_as_string(hide_password=False))
    monkeypatch.setenv("COLUMNS", "200")
    result = CliRunner().invoke(app, ["match", "--date", "2026-12-01", "--config-dir", str(CONFIG)])
    assert result.exit_code == 1
    assert BEFORE_GROUPING in result.output
    assert "alembic upgrade head" in result.output
    with behind.connect() as connection:
        # Not even the rule set was published.
        assert connection.scalar(text("select count(*) from rule_set")) == 0


def check_constraint(engine: Engine, table: str, column: str) -> str:
    with engine.connect() as connection:
        (definition,) = connection.execute(
            text(
                "select pg_get_constraintdef(oid) from pg_constraint"
                " where conrelid = cast(:table as regclass) and contype = 'c'"
                " and pg_get_constraintdef(oid) like :column"
            ),
            {"table": table, "column": f"%({column} %"},
        ).scalars()
    return definition


@pytest.mark.parametrize(
    ("table", "column", "values"),
    [
        ("match_group", "leg", Leg),
        ("match_group", "stage", Stage),
        ("match_member", "record_type", RecordType),
        ("match_member", "role", Role),
        ("break_item", "cause", Cause),
        ("break_item", "state", BreakState),
        ("break_item", "severity", Severity),
        ("audit_event", "action", Action),
        ("audit_event", "actor_kind", ActorKind),
        ("proposal", "action", ProposedAction),
    ],
)
def test_every_value_the_engine_writes_is_allowed_by_the_migrated_schema(
    db: Engine, table: str, column: str, values: type[StrEnum]
) -> None:
    # Alembic's autogenerate does not compare check constraints, so the
    # comparison below cannot see this. It is exactly what broke in the field.
    definition = check_constraint(db, table, column)
    missing = [v.value for v in values if f"'{v.value}'::text" not in definition]
    assert missing == [], f"{table}.{column} constraint is {definition}"


def test_the_migrated_schema_matches_the_models(db: Engine) -> None:
    with db.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        differences = compare_metadata(context, Base.metadata)
    assert differences == []
