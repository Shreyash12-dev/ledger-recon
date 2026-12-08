"""Engine creation. The database URL comes from DATABASE_URL (or .env)."""

from __future__ import annotations

import os

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine

# Used when DATABASE_URL is unset. It names no port, so the driver's own default
# applies (or PGPORT). A machine that needs another port says so in .env.
DEFAULT_DATABASE_URL = "postgresql+psycopg://recon:recon@localhost/recon"


def database_url() -> str:
    load_dotenv()
    return os.environ.get("DATABASE_URL") or DEFAULT_DATABASE_URL


def make_engine(url: str | None = None) -> Engine:
    return create_engine(url or database_url())
