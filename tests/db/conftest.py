"""A real Postgres for the ingest tests.

The tests run against a separate database, TEST_DATABASE_URL or DATABASE_URL with
``_test`` appended, which they create, wipe and migrate. The development database
is never touched.

``db`` connects the way the application does, as the unprivileged application
role, so a missing grant fails a test. ``owner`` is the login the migrations run
as, for the few tests that need a superuser.
"""

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.exc import OperationalError

from recon.db.models import Base
from recon.db.session import database_url, make_engine

REPO = Path(__file__).resolve().parents[2]


def alembic_config(engine: Engine) -> Config:
    """Alembic pointed at ``engine``'s database: the only way the test schema is built."""
    config = Config(str(REPO / "alembic.ini"))
    rendered = engine.url.render_as_string(hide_password=False)
    config.set_main_option("sqlalchemy.url", rendered.replace("%", "%%"))
    return config


@pytest.fixture(scope="session")
def migrated_engine() -> Iterator[Engine]:
    dev = make_url(database_url())  # DATABASE_URL, .env, or the default
    if os.environ.get("TEST_DATABASE_URL"):
        url = make_url(os.environ["TEST_DATABASE_URL"])
    else:
        url = dev.set(database=f"{dev.database}_test")
    name = url.database or ""
    if not name.endswith("_test"):
        pytest.fail(f"refusing to wipe {name!r}: the test database name must end in _test")

    admin = create_engine(
        url.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": 5},
    )
    try:
        with admin.connect() as connection:
            exists = connection.scalar(
                text("select 1 from pg_database where datname = :name"), {"name": name}
            )
            if not exists:
                connection.execute(text(f'create database "{name}"'))
    except OperationalError as exc:
        pytest.fail(f"Postgres is not reachable; run `docker compose up -d`. {exc.orig}")
    finally:
        admin.dispose()

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("drop schema public cascade"))
        connection.execute(text("create schema public"))
    command.upgrade(alembic_config(engine), "head")
    yield engine
    engine.dispose()


def _wipe(engine: Engine) -> None:
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    with engine.begin() as connection:
        # audit_event refuses truncate by trigger; only a superuser can switch that off.
        connection.execute(text("set local session_replication_role = replica"))
        connection.execute(text(f"truncate {tables} restart identity cascade"))


@pytest.fixture(scope="session")
def app_engine(migrated_engine: Engine) -> Iterator[Engine]:
    """The test database as the application sees it: the application role."""
    engine = make_engine(migrated_engine.url.render_as_string(hide_password=False))
    yield engine
    engine.dispose()


@pytest.fixture
def wipe(migrated_engine: Engine) -> Callable[[], None]:
    """Empty every table, for tests that compare two ingests of the same data."""
    return lambda: _wipe(migrated_engine)


@pytest.fixture
def db(migrated_engine: Engine, app_engine: Engine) -> Engine:
    _wipe(migrated_engine)
    return app_engine


@pytest.fixture
def owner(db: Engine, migrated_engine: Engine) -> Engine:
    """The emptied test database as its owner, a superuser."""
    return migrated_engine


@pytest.fixture
def alembic_cfg(migrated_engine: Engine) -> Config:
    """Alembic for the test database, for tests that move it between revisions."""
    return alembic_config(migrated_engine)
