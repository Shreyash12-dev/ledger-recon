"""Property tests for recon.clock."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from hypothesis import assume, given
from hypothesis import strategies as st

from recon.clock import business_days_after, is_after_cutoff, to_utc

ZONES = [
    "UTC",
    "Asia/Kolkata",
    "Asia/Kathmandu",
    "America/New_York",
    "Europe/London",
    "Australia/Sydney",
]
WEEKEND = {5, 6}  # Saturday, Sunday by date.weekday()

instants = st.datetimes(
    # Hypothesis takes naive bounds and attaches the timezone itself.
    min_value=datetime(2000, 1, 1),
    max_value=datetime(2100, 1, 1),
    timezones=st.just(UTC),
)
dates = st.dates(min_value=date(2000, 1, 1), max_value=date(2099, 12, 31))
holiday_sets = st.sets(dates, max_size=40)


def is_business_day(d: date, holidays: set[date]) -> bool:
    return d.weekday() not in WEEKEND and d not in holidays


def local_is_unambiguous(naive: datetime, zone: ZoneInfo) -> bool:
    return (
        naive.replace(tzinfo=zone, fold=0).utcoffset()
        == naive.replace(tzinfo=zone, fold=1).utcoffset()
    )


# --- to_utc ----------------------------------------------------------------


@given(instants, st.sampled_from(ZONES), st.sampled_from([" ", "T"]))
def test_to_utc_inverts_local_rendering(instant: datetime, tz_name: str, sep: str) -> None:
    zone = ZoneInfo(tz_name)
    naive = instant.astimezone(zone).replace(tzinfo=None)
    text = naive.isoformat(sep=sep)
    if local_is_unambiguous(naive, zone):
        assert to_utc(text, tz_name) == instant
    else:
        try:
            to_utc(text, tz_name)
        except ValueError:
            pass
        else:
            raise AssertionError(f"ambiguous local time {text} in {tz_name} was accepted")


@given(instants, st.sampled_from(ZONES))
def test_to_utc_with_explicit_matching_offset_always_inverts(
    instant: datetime, tz_name: str
) -> None:
    local = instant.astimezone(ZoneInfo(tz_name))
    assert to_utc(local.isoformat(), tz_name) == instant


@given(instants, st.sampled_from(ZONES))
def test_to_utc_result_is_utc(instant: datetime, tz_name: str) -> None:
    local = instant.astimezone(ZoneInfo(tz_name))
    result = to_utc(local.isoformat(), tz_name)
    assert result.tzinfo is UTC


# --- is_after_cutoff -------------------------------------------------------


@given(dates, st.times(), st.times())
def test_is_after_cutoff_is_strict_wall_clock_comparison(d: date, wall: time, cutoff: time) -> None:
    assert is_after_cutoff(datetime.combine(d, wall), cutoff) == (wall > cutoff)


@given(instants, st.sampled_from(ZONES), st.times())
def test_is_after_cutoff_ignores_tzinfo_and_reads_wall_clock(
    instant: datetime, tz_name: str, cutoff: time
) -> None:
    local = instant.astimezone(ZoneInfo(tz_name))
    assert is_after_cutoff(local, cutoff) == is_after_cutoff(local.replace(tzinfo=None), cutoff)


# --- business_days_after ---------------------------------------------------


@given(dates, holiday_sets)
def test_zero_days_is_identity(start: date, holidays: set[date]) -> None:
    assert business_days_after(start, 0, holidays) == start


@given(dates, st.integers(min_value=1, max_value=60), holiday_sets)
def test_lands_on_a_business_day_after_exactly_n_of_them(
    start: date, n: int, holidays: set[date]
) -> None:
    result = business_days_after(start, n, holidays)
    assert result > start
    assert is_business_day(result, holidays)
    span = (result - start).days
    counted = sum(
        1 for i in range(1, span + 1) if is_business_day(start + timedelta(days=i), holidays)
    )
    assert counted == n


@given(dates, st.integers(min_value=0, max_value=60), holiday_sets)
def test_strictly_increasing_in_n(start: date, n: int, holidays: set[date]) -> None:
    assert business_days_after(start, n + 1, holidays) > business_days_after(start, n, holidays)


@given(dates, st.integers(min_value=0, max_value=60), holiday_sets, dates)
def test_adding_a_holiday_never_makes_the_result_earlier(
    start: date, n: int, holidays: set[date], extra: date
) -> None:
    assume(extra not in holidays)
    before = business_days_after(start, n, holidays)
    after = business_days_after(start, n, holidays | {extra})
    assert after >= before


@given(dates, st.integers(min_value=0, max_value=60))
def test_weekdays_only_moves_at_most_n_plus_weekends(start: date, n: int) -> None:
    # With no holidays, n business days never take more than n + 2*ceil(n/5) + 2 calendar days.
    result = business_days_after(start, n, set())
    assert (result - start).days <= n + 2 * (n // 5 + 1) + 2
