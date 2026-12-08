"""Example tests for recon.clock, including the cutoff example from DESIGN.md."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from recon.clock import business_days_after, is_after_cutoff, to_utc

IST = "Asia/Kolkata"
NY = "America/New_York"

# --- to_utc ----------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "2026-12-01 23:52:00",
        "2026-12-01T23:52:00",
        "2026-12-01T23:52",
        "2026-12-01T23:52:00+05:30",  # an offset that agrees with the zone
    ],
)
def test_to_utc_ist(text: str) -> None:
    result = to_utc(text, IST)
    assert result == datetime(2026, 12, 1, 18, 22, tzinfo=UTC)
    assert result.utcoffset() == timedelta(0)
    assert result.tzinfo is UTC


def test_to_utc_keeps_microseconds() -> None:
    assert to_utc("2026-12-01 23:52:00.123456", IST) == datetime(
        2026, 12, 1, 18, 22, 0, 123_456, tzinfo=UTC
    )


def test_to_utc_quarter_hour_zone() -> None:
    assert to_utc("2026-12-01 12:00:00", "Asia/Kathmandu") == datetime(
        2026, 12, 1, 6, 15, tzinfo=UTC
    )


def test_to_utc_after_spring_forward() -> None:
    assert to_utc("2026-03-08 03:30:00", NY) == datetime(2026, 3, 8, 7, 30, tzinfo=UTC)


def test_to_utc_refuses_offset_that_disagrees_with_zone() -> None:
    with pytest.raises(ValueError, match="offset"):
        to_utc("2026-12-01T23:52:00+00:00", IST)


def test_to_utc_refuses_nonexistent_local_time() -> None:
    # 2026-03-08 02:30 never happens in New York: clocks jump from 02:00 to 03:00.
    with pytest.raises(ValueError, match="exist"):
        to_utc("2026-03-08 02:30:00", NY)


def test_to_utc_refuses_ambiguous_local_time() -> None:
    # 2026-11-01 01:30 happens twice in New York.
    with pytest.raises(ValueError, match="ambiguous"):
        to_utc("2026-11-01 01:30:00", NY)


def test_to_utc_accepts_ambiguous_time_when_offset_disambiguates() -> None:
    assert to_utc("2026-11-01T01:30:00-04:00", NY) == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert to_utc("2026-11-01T01:30:00-05:00", NY) == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)


@pytest.mark.parametrize("tz_name", ["Mars/Olympus_Mons", "", "IST", "../etc/passwd"])
def test_to_utc_refuses_unknown_zone(tz_name: str) -> None:
    with pytest.raises(ValueError, match="zone"):
        to_utc("2026-12-01 23:52:00", tz_name)


@pytest.mark.parametrize(
    "text",
    ["2026-12-01", "yesterday", "", "23:52", "2026-13-01 10:00", "2026-12-01 25:00"],
)
def test_to_utc_refuses_text_without_a_valid_date_and_time(text: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 -- any parse failure is acceptable here
        to_utc(text, IST)


# --- is_after_cutoff -------------------------------------------------------

CUTOFF = time(23, 0)


@pytest.mark.parametrize(
    ("wall", "expected"),
    [
        (time(23, 52), True),  # the DESIGN.md example
        (time(23, 0, 0, 1), True),
        (time(23, 0), False),  # exactly at cutoff stays in the current cycle
        (time(22, 59, 59, 999_999), False),
        (time(0, 0), False),
        (time(12, 0), False),
    ],
)
def test_is_after_cutoff(wall: time, expected: bool) -> None:
    assert is_after_cutoff(datetime.combine(date(2026, 12, 1), wall), CUTOFF) is expected


def test_is_after_cutoff_uses_wall_clock_of_an_aware_datetime() -> None:
    local = datetime(2026, 12, 1, 23, 52, tzinfo=ZoneInfo(IST))
    assert is_after_cutoff(local, CUTOFF) is True


# --- business_days_after ---------------------------------------------------

TUE_DEC_01 = date(2026, 12, 1)
WED_DEC_02 = date(2026, 12, 2)
THU_DEC_03 = date(2026, 12, 3)
FRI_DEC_04 = date(2026, 12, 4)
SAT_DEC_05 = date(2026, 12, 5)
MON_DEC_07 = date(2026, 12, 7)
TUE_DEC_08 = date(2026, 12, 8)
THU_DEC_24 = date(2026, 12, 24)
FRI_DEC_25 = date(2026, 12, 25)
MON_DEC_28 = date(2026, 12, 28)


def test_calendar_assumptions() -> None:
    assert TUE_DEC_01.strftime("%a") == "Tue"
    assert SAT_DEC_05.strftime("%a") == "Sat"
    assert FRI_DEC_25.strftime("%a") == "Fri"


def test_design_doc_cutoff_example() -> None:
    # Captured after cutoff on 1 Dec, so it joins the 2 Dec cycle; T+2 credit is 4 Dec.
    assert business_days_after(TUE_DEC_01, 1, set()) == WED_DEC_02
    assert business_days_after(WED_DEC_02, 2, set()) == FRI_DEC_04


@pytest.mark.parametrize(
    ("start", "n", "holidays", "expected"),
    [
        (FRI_DEC_04, 1, set(), MON_DEC_07),
        (THU_DEC_03, 2, set(), MON_DEC_07),
        (SAT_DEC_05, 1, set(), MON_DEC_07),
        (THU_DEC_24, 1, {FRI_DEC_25}, MON_DEC_28),
        (FRI_DEC_04, 1, {MON_DEC_07}, TUE_DEC_08),
        (FRI_DEC_04, 0, set(), FRI_DEC_04),
        (SAT_DEC_05, 0, set(), SAT_DEC_05),  # n=0 never moves, even off a weekend
        (TUE_DEC_01, 5, set(), TUE_DEC_08),
    ],
)
def test_business_days_after(start: date, n: int, holidays: set[date], expected: date) -> None:
    assert business_days_after(start, n, holidays) == expected


def test_business_days_after_refuses_negative_n() -> None:
    with pytest.raises(ValueError, match="n"):
        business_days_after(TUE_DEC_01, -1, set())


def test_business_days_after_does_not_mutate_holidays() -> None:
    holidays = {FRI_DEC_25}
    business_days_after(THU_DEC_24, 3, holidays)
    assert holidays == {FRI_DEC_25}
