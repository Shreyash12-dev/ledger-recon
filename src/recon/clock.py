"""Timezones, settlement cutoffs and business-day arithmetic.

The cutoff time, timezone, lag and holiday list all come from the rule set; this
module only knows how to apply them. Weekends are Saturday and Sunday.
"""

from __future__ import annotations

import calendar
import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_WEEKEND = frozenset({calendar.SATURDAY, calendar.SUNDAY})

_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# A date, a T or space, and at least hours and minutes. fromisoformat checks the rest.
_HAS_DATE_AND_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}")


def to_utc(local_text: str, tz_name: str) -> datetime:
    """Interpret an ISO-8601 local wall-clock timestamp in ``tz_name`` and return it in UTC.

    The text must carry a time of day. If it also carries a UTC offset, that
    offset must agree with ``tz_name`` at that instant. A local time that does
    not exist or occurs twice in ``tz_name`` (a DST transition) is refused
    rather than guessed. Raises ``ValueError`` on any of these.
    """
    zone = _zone(tz_name)
    text = local_text.strip()
    if not _HAS_DATE_AND_TIME.match(text):
        raise ValueError(f"timestamp needs a date and a time of day: {local_text!r}")
    parsed = datetime.fromisoformat(text)

    if parsed.tzinfo is not None:
        instant = parsed.astimezone(UTC)
        zone_offset = instant.astimezone(zone).utcoffset()
        if parsed.utcoffset() != zone_offset:
            raise ValueError(
                f"offset in {local_text!r} disagrees with {tz_name} ({zone_offset}) at that instant"
            )
        return instant

    first = parsed.replace(tzinfo=zone, fold=0)
    second = parsed.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        round_trip = first.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
        if round_trip != parsed:
            raise ValueError(f"{local_text!r} does not exist in {tz_name} (clocks skip it)")
        raise ValueError(f"{local_text!r} is ambiguous in {tz_name} (clocks repeat it)")
    return first.astimezone(UTC)


def format_utc(instant: datetime) -> str:
    """Render an aware datetime as UTC text: ``YYYY-MM-DDTHH:MM:SSZ``.

    Microseconds are appended only when non-zero. ``to_utc(text, "UTC")``
    reads the result back exactly. A naive datetime raises ``ValueError``.
    """
    if instant.utcoffset() is None:
        raise ValueError(f"format_utc needs an aware datetime, got naive {instant!r}")
    return instant.astimezone(UTC).replace(tzinfo=None).isoformat() + "Z"


def format_local(wall_clock: datetime) -> str:
    """Render a naive wall-clock datetime as ``YYYY-MM-DD HH:MM:SS``.

    Microseconds are appended only when non-zero. An aware datetime raises
    ``ValueError``: local text never carries an offset of its own.
    """
    if wall_clock.tzinfo is not None:
        raise ValueError(f"format_local needs a naive wall-clock time, got aware {wall_clock!r}")
    return wall_clock.isoformat(sep=" ")


def format_date(day: date) -> str:
    """Render a date as ``YYYY-MM-DD``. A ``datetime`` raises ``TypeError``."""
    if isinstance(day, datetime):
        raise TypeError("format_date takes a date; use format_utc or format_local for a datetime")
    return day.isoformat()


def add_days(day: date, n: int) -> date:
    """Return the date ``n`` calendar days after ``day``; ``n`` may be negative.

    A ``datetime`` raises ``TypeError``: shifting a timestamp is ``add_seconds``.
    """
    if isinstance(day, datetime):
        raise TypeError("add_days takes a date; use add_seconds to shift a datetime")
    return day + timedelta(days=n)


def add_seconds(moment: datetime, n: int) -> datetime:
    """Return ``moment`` shifted by ``n`` seconds; ``n`` may be negative.

    A naive datetime moves on the wall clock. An aware datetime moves by
    elapsed time, so crossing a DST change lands on the correct local time,
    and the result keeps the input's tzinfo.
    """
    shift = timedelta(seconds=n)
    if moment.tzinfo is None:
        return moment + shift
    # Aware arithmetic in Python is wall-clock arithmetic within one tzinfo, so
    # go through UTC to move by elapsed time.
    return (moment.astimezone(UTC) + shift).astimezone(moment.tzinfo)


def to_local(instant: datetime, tz_name: str) -> datetime:
    """``instant`` on the wall clock of ``tz_name``: the same moment, written in that zone.

    A naive datetime raises: a UTC instant is needed.
    """
    if instant.tzinfo is None:
        raise ValueError(f"naive datetime {instant!r}: a UTC instant is needed")
    return instant.astimezone(_zone(tz_name))


def local_date(instant: datetime, tz_name: str) -> date:
    """The calendar date ``instant`` falls on in ``tz_name``. A naive datetime raises."""
    return to_local(instant, tz_name).date()


def days_apart(first: date, second: date) -> int:
    """The number of calendar days between two dates, whichever comes first."""
    return abs((second - first).days)


def _zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError(f"unknown time zone {tz_name!r}") from exc


def is_after_cutoff(local_dt: datetime, cutoff_time: time) -> bool:
    """True when the wall-clock time of ``local_dt`` is strictly later than ``cutoff_time``.

    ``local_dt`` must already be expressed in the settlement timezone. A capture
    at exactly the cutoff belongs to the current cycle.
    """
    # datetime.time() drops tzinfo, which is the point: compare wall clocks.
    return local_dt.time() > cutoff_time


def business_days_after(start: date, n: int, holidays: set[date]) -> date:
    """Return the date ``n`` business days after ``start``.

    Business days exclude Saturdays, Sundays and ``holidays``. ``start`` itself
    is not counted, so ``n == 0`` returns ``start`` unchanged. ``n`` must be
    non-negative.
    """
    if n < 0:
        raise ValueError(f"n must be non-negative, got {n}")
    one_day = timedelta(days=1)
    current = start
    remaining = n
    while remaining:
        current += one_day
        if current.weekday() not in _WEEKEND and current not in holidays:
            remaining -= 1
    return current


def parse_date(text: str, fmt: str | None = None) -> date:
    """Parse a date: ``YYYY-MM-DD`` exactly, or the ``strptime`` format a mapping declares."""
    if fmt is not None:
        return datetime.strptime(text, fmt).date()
    if not _ISO_DATE.fullmatch(text):
        raise ValueError(f"not a YYYY-MM-DD date: {text!r}")
    return date.fromisoformat(text)


def parse_local(text: str, fmt: str) -> datetime:
    """Parse a wall-clock time in a declared ``strptime`` format, as a naive datetime.

    Zones are applied by ``to_utc``, so a format that reads an offset is refused.
    """
    parsed = datetime.strptime(text, fmt)
    if parsed.tzinfo is not None:
        raise ValueError(f"offset in {text!r}: use an ISO-8601 column without a format instead")
    return parsed
