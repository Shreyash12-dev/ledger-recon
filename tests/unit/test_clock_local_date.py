"""Local dates and day distances, used to put records in date buckets."""

from datetime import UTC, date, datetime

import pytest

from recon.clock import days_apart, local_date


def test_local_date_uses_the_zone_not_utc() -> None:
    # 00:00:07 IST on 1 December is still 30 November in UTC.
    instant = datetime(2026, 11, 30, 18, 30, 7, tzinfo=UTC)
    assert local_date(instant, "Asia/Kolkata") == date(2026, 12, 1)
    assert local_date(instant, "UTC") == date(2026, 11, 30)


def test_local_date_refuses_a_naive_datetime() -> None:
    with pytest.raises(ValueError, match="naive"):
        local_date(datetime(2026, 12, 1, 12, 0), "Asia/Kolkata")


def test_local_date_refuses_an_unknown_zone() -> None:
    with pytest.raises(ValueError, match="unknown time zone"):
        local_date(datetime(2026, 12, 1, tzinfo=UTC), "Mars/Olympus")


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (date(2026, 12, 1), date(2026, 12, 1), 0),
        (date(2026, 12, 1), date(2026, 12, 3), 2),
        (date(2026, 12, 3), date(2026, 12, 1), 2),
        (date(2026, 12, 31), date(2027, 1, 1), 1),
    ],
)
def test_days_apart_is_an_absolute_count(a: date, b: date, expected: int) -> None:
    assert days_apart(a, b) == expected


def test_to_local_is_the_same_instant_on_the_zones_wall_clock() -> None:
    from recon.clock import to_local  # noqa: PLC0415

    instant = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
    local = to_local(instant, "Asia/Kolkata")
    assert (local.hour, local.minute, local.day) == (23, 30, 1)
    assert local == instant  # one instant, written in another zone


def test_to_local_refuses_what_local_date_refuses() -> None:
    from recon.clock import to_local  # noqa: PLC0415

    with pytest.raises(ValueError, match="naive"):
        to_local(datetime(2026, 12, 1, 12, 0), "Asia/Kolkata")
    with pytest.raises(ValueError, match="unknown time zone"):
        to_local(datetime(2026, 12, 1, tzinfo=UTC), "Mars/Olympus")
