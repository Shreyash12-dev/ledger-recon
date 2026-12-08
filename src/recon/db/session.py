"""Engine creation. The database URL comes from DATABASE_URL (or .env)."""

from __future__ import annotations

import os

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine


def database_url() -> str:
    load_dotenv()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set; copy .env.example to .env and fill it in")
    return url


def make_engine(url: str | None = None) -> Engine:
    return create_engine(url or database_url())
