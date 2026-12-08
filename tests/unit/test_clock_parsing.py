"""Parsing source dates and times, ISO by default or in a declared format."""

from datetime import date, datetime

import pytest

from recon.clock import parse_date, parse_local


def test_parse_date_iso() -> None:
    assert parse_date("2026-12-03") == date(2026, 12, 3)


@pytest.mark.parametrize(("text", "fmt"), [("03/12/26", "%d/%m/%y"), ("03-Dec-2026", "%d-%b-%Y")])
def test_parse_date_with_a_declared_format(text: str, fmt: str) -> None:
    assert parse_date(text, fmt) == date(2026, 12, 3)


@pytest.mark.parametrize("text", ["", "20261203", "2026-12-3", "03/12/2026", "2026-13-01"])
def test_parse_date_iso_is_strict(text: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 -- any parse failure is acceptable here
        parse_date(text)


def test_parse_date_refuses_text_that_does_not_fit_the_format() -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        parse_date("2026-12-03", "%d/%m/%y")


def test_parse_local_with_a_declared_format() -> None:
    assert parse_local("01/12/2026 23:52", "%d/%m/%Y %H:%M") == datetime(2026, 12, 1, 23, 52)


def test_parse_local_refuses_an_offset() -> None:
    with pytest.raises(ValueError, match="offset"):
        parse_local("01/12/2026 23:52 +0530", "%d/%m/%Y %H:%M %z")
