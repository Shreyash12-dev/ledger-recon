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
