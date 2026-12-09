"""Refuse to work against a database whose schema is not the one this code was written for.

The schema is whatever the Alembic migrations build, so "current" means the
database's ``alembic_version`` is exactly the migration head. A database that is
behind would fail half-way through a run on a constraint or a missing column; one
that is ahead was migrated by newer code. Either way, stop before writing.
"""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine

ALEMBIC_INI = Path(__file__).resolve().parents[3] / "alembic.ini"


class SchemaOutOfDateError(RuntimeError):
    """The database is not at the migration head."""


def migration_heads(ini: Path = ALEMBIC_INI) -> frozenset[str]:
    """The revision(s) the migrations end at."""
    if not ini.is_file():
        raise SchemaOutOfDateError(f"no Alembic configuration at {ini}")
    return frozenset(ScriptDirectory.from_config(Config(str(ini))).get_heads())


def database_heads(engine: Engine) -> frozenset[str]:
    """The revision(s) the database says it is at; empty if it was never migrated."""
    with engine.connect() as connection:
        return frozenset(MigrationContext.configure(connection).get_current_heads())


def _named(revisions: frozenset[str]) -> str:
    return ", ".join(sorted(revisions)) or "no revision"


def assert_schema_current(engine: Engine) -> None:
    """Raise ``SchemaOutOfDateError`` unless the database is at the migration head."""
    wanted, found = migration_heads(), database_heads(engine)
    if found != wanted:
        raise SchemaOutOfDateError(
            f"database schema is at {_named(found)}, but this code needs {_named(wanted)}: "
            "run `uv run python -m alembic upgrade head`"
        )
