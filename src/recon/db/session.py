"""Engine creation. The database URL comes from DATABASE_URL (or .env).

The application never works as the login it connects with. Every connection
switches to ``APP_ROLE``, which the migrations create without superuser rights
and without UPDATE, DELETE or TRUNCATE on ``audit_event``. That is what makes
the revoked grant real: a superuser ignores grants, and the development login
is a superuser.

The login must be allowed to take the role: a superuser always is, and any
other login needs ``grant recon_app to <login>``. Migrations do not go through
here; they run as the login itself, which owns the schema.
"""

from __future__ import annotations

import os

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine, make_url

# Used when DATABASE_URL is unset. It names no port, so the driver's own default
# applies (or PGPORT). A machine that needs another port says so in .env.
DEFAULT_DATABASE_URL = "postgresql+psycopg://recon:recon@localhost/recon"

# Created by migration 0007. Kept in step with it by tests/db/test_audit.py.
APP_ROLE = "recon_app"


def database_url() -> str:
    load_dotenv()
    return os.environ.get("DATABASE_URL") or DEFAULT_DATABASE_URL


def make_engine(url: str | None = None, *, connect_timeout: int | None = None) -> Engine:
    """An engine whose every connection acts as ``APP_ROLE``.

    The role is set at connection start, so it survives the pool's rollbacks,
    which would undo a plain ``SET ROLE`` issued inside a transaction.
    ``connect_timeout`` (seconds) applies unless the URL sets its own.
    """
    parsed = make_url(url or database_url())
    query: dict[str, str] = {}
    options = f"-c role={APP_ROLE}"
    given = parsed.query.get("options")
    if given:  # keep any options DATABASE_URL already carries
        options = f"{given if isinstance(given, str) else ' '.join(given)} {options}"
    query["options"] = options
    if connect_timeout is not None and "connect_timeout" not in parsed.query:
        query["connect_timeout"] = str(connect_timeout)
    return create_engine(parsed.update_query_dict(query))
