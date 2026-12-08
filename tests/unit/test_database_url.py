"""Where the connection string comes from."""

import pytest
from sqlalchemy import make_url

from recon.db import session


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "load_dotenv", lambda: False)


def test_the_environment_variable_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://a:b@db.example:6000/c")
    assert session.database_url() == "postgresql+psycopg://a:b@db.example:6000/c"


@pytest.mark.parametrize("value", [None, ""])
def test_the_default_names_no_port(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("DATABASE_URL", value)
    url = make_url(session.database_url())
    assert (url.host, url.database, url.port) == ("localhost", "recon", None)
