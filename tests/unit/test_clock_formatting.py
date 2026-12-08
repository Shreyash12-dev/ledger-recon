"""Example tests for the clock.py formatting and shifting helpers."""

from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from recon.clock import add_days, add_seconds, format_date, format_local, format_utc, to_utc

IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")

# --- format_utc ------------------------------------------------------------


def test_format_utc_of_a_utc_instant() -> None:
    assert format_utc(datetime(2026, 12, 1, 18, 22, tzinfo=UTC)) == "2026-12-01T18:22:00Z"


def test_format_utc_converts_other_zones() -> None:
    assert format_utc(datetime(2026, 12, 1, 23, 52, tzinfo=IST)) == "2026-12-01T18:22:00Z"
    fixed = timezone(timedelta(hours=-5))
    assert format_utc(datetime(2026, 12, 1, 23, 0, tzinfo=fixed)) == "2026-12-02T04:00:00Z"


def test_format_utc_keeps_microseconds_only_when_present() -> None:
    assert format_utc(datetime(2026, 12, 1, 0, 0, 0, 5, tzinfo=UTC)) == (
        "2026-12-01T00:00:00.000005Z"
    )


def test_format_utc_refuses_naive() -> None:
    with pytest.raises(ValueError, match="naive"):
        format_utc(datetime(2026, 12, 1, 18, 22))


def test_format_utc_reads_back_through_to_utc() -> None:
    instant = datetime(2026, 12, 1, 18, 22, 7, tzinfo=UTC)
    assert to_utc(format_utc(instant), "UTC") == instant


# --- format_local ----------------------------------------------------------


def test_format_local() -> None:
    assert format_local(datetime(2026, 12, 1, 23, 52)) == "2026-12-01 23:52:00"


def test_format_local_keeps_microseconds_only_when_present() -> None:
    wall = datetime(2026, 12, 1, 23, 52, 0, 120_000)
    assert format_local(wall) == "2026-12-01 23:52:00.120000"


def test_format_local_refuses_aware() -> None:
    with pytest.raises(ValueError, match="aware"):
        format_local(datetime(2026, 12, 1, 23, 52, tzinfo=IST))


def test_format_local_reads_back_through_to_utc() -> None:
    text = format_local(datetime(2026, 12, 1, 23, 52))
    assert to_utc(text, "Asia/Kolkata") == datetime(2026, 12, 1, 18, 22, tzinfo=UTC)


# --- format_date -----------------------------------------------------------


def test_format_date() -> None:
    assert format_date(date(2026, 1, 5)) == "2026-01-05"


def test_format_date_refuses_datetime() -> None:
    with pytest.raises(TypeError):
        format_date(datetime(2026, 1, 5, tzinfo=UTC))


# --- add_days --------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "n", "expected"),
    [
        (date(2026, 12, 1), 0, date(2026, 12, 1)),
        (date(2026, 12, 1), -21, date(2026, 11, 10)),  # a three-week-old capture
        (date(2026, 12, 31), 1, date(2027, 1, 1)),
        (date(2028, 2, 28), 1, date(2028, 2, 29)),  # leap year
        (date(2026, 3, 1), -1, date(2026, 2, 28)),
    ],
)
def test_add_days(day: date, n: int, expected: date) -> None:
    assert add_days(day, n) == expected


def test_add_days_refuses_datetime() -> None:
    with pytest.raises(TypeError):
        add_days(datetime(2026, 12, 1, tzinfo=UTC), 1)


# --- add_seconds -----------------------------------------------------------


def test_add_seconds_naive_moves_the_wall_clock() -> None:
    wall = datetime(2026, 12, 1, 23, 59, 58)
    assert add_seconds(wall, 3) == datetime(2026, 12, 2, 0, 0, 1)


def test_add_seconds_negative() -> None:
    wall = datetime(2026, 12, 1, 0, 0, 0)
    assert add_seconds(wall, -1) == datetime(2026, 11, 30, 23, 59, 59)


def test_add_seconds_aware_moves_elapsed_time_across_dst() -> None:
    # One second after 01:59:59 EST is 03:00:00 EDT, not the missing 02:00:00.
    before = datetime(2026, 3, 8, 1, 59, 59, tzinfo=NY)
    after = add_seconds(before, 1)
    assert after.tzinfo is NY
    assert (after.hour, after.minute, after.second) == (3, 0, 0)
    assert after.astimezone(UTC) - before.astimezone(UTC) == timedelta(seconds=1)
