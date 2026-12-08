"""Property tests for the clock.py formatting and shifting helpers."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from hypothesis import given
from hypothesis import strategies as st

from recon.clock import add_days, add_seconds, format_date, format_local, format_utc, to_utc

ZONES = ["UTC", "Asia/Kolkata", "America/New_York", "Australia/Sydney"]

instants = st.datetimes(
    min_value=datetime(2000, 1, 1),
    max_value=datetime(2100, 1, 1),
    timezones=st.just(UTC),
)
walls = st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2100, 1, 1))
dates = st.dates(min_value=date(2000, 1, 1), max_value=date(2099, 12, 31))
shifts = st.integers(min_value=-(10**8), max_value=10**8)


@given(instants, st.sampled_from(ZONES))
def test_format_utc_round_trips_through_to_utc(instant: datetime, tz_name: str) -> None:
    text = format_utc(instant.astimezone(ZoneInfo(tz_name)))
    assert text.endswith("Z")
    assert to_utc(text, "UTC") == instant


@given(walls)
def test_format_local_round_trips_through_fromisoformat(wall: datetime) -> None:
    text = format_local(wall)
    assert datetime.fromisoformat(text) == wall
    assert "T" not in text
    assert "+" not in text


@given(dates)
def test_format_date_round_trips(day: date) -> None:
    assert date.fromisoformat(format_date(day)) == day


@given(dates, st.integers(min_value=-3000, max_value=3000))
def test_add_days_is_calendar_arithmetic(day: date, n: int) -> None:
    assert add_days(day, n) - day == timedelta(days=n)
    assert add_days(add_days(day, n), -n) == day


@given(walls, shifts)
def test_add_seconds_naive_is_wall_clock_arithmetic(wall: datetime, n: int) -> None:
    assert add_seconds(wall, n) - wall == timedelta(seconds=n)
    assert add_seconds(add_seconds(wall, n), -n) == wall


@given(instants, st.sampled_from(ZONES), shifts)
def test_add_seconds_aware_is_elapsed_time(instant: datetime, tz_name: str, n: int) -> None:
    zone = ZoneInfo(tz_name)
    moved = add_seconds(instant.astimezone(zone), n)
    assert moved.tzinfo is zone
    assert moved.astimezone(UTC) - instant == timedelta(seconds=n)
