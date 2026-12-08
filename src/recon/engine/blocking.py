"""Candidate blocking: counterparts for a record, without scanning every record.

Each record is filed under ``(currency, date bucket, amount bucket)``. Bucket
widths come from the ``amount_date`` tolerance: the absolute amount floor and
the date window. A lookup covers the record's own bucket and every neighbour
that its reach touches, so a counterpart just across a bucket boundary is never
missed. When the reach is no wider than a bucket, that is the bucket and the one
either side of it. A wider reach, such as a basis-point band on a large amount,
covers more buckets rather than missing anything.

Candidates come back filtered to the reach and in natural-key order, never in
the order a dictionary or the input happened to hold them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date

from recon.clock import add_days, days_apart
from recon.money import bucket, net_of, total, within
from recon.rules.schema import RuleSet


@dataclass(frozen=True)
class Position:
    """Where a record sits for blocking: an amount in a currency on a day."""

    currency: str
    day: date
    amount_minor: int


@dataclass(frozen=True)
class Widths:
    amount_minor: int
    days: int


def widths_for(rules: RuleSet) -> Widths:
    """Bucket widths from the ``amount_date`` tolerance, at least one unit each."""
    tolerance = rules.tolerances.amount_date
    return Widths(amount_minor=max(tolerance.amount_minor, 1), days=max(tolerance.date_days, 1))


BlockKey = tuple[str, int, int]


def _day_bucket(day: date, width: int) -> int:
    return day.toordinal() // width


class BlockIndex[T]:
    """Records filed by block key, for repeated candidate lookups."""

    def __init__(
        self, entries: Iterable[tuple[Position, T]], widths: Widths, key: Callable[[T], str]
    ) -> None:
        self._widths = widths
        self._key = key
        self._blocks: dict[BlockKey, list[tuple[Position, T]]] = {}
        for position, item in entries:
            self._blocks.setdefault(self._block_of(position), []).append((position, item))

    def _block_of(self, position: Position) -> BlockKey:
        return (
            position.currency,
            _day_bucket(position.day, self._widths.days),
            bucket(position.amount_minor, self._widths.amount_minor),
        )

    def candidates(self, at: Position, amount_reach: int, day_reach: int) -> list[T]:
        """Every record within ``amount_reach`` and ``day_reach`` of ``at``, by natural key."""
        widths = self._widths
        days = range(
            _day_bucket(add_days(at.day, -day_reach), widths.days),
            _day_bucket(add_days(at.day, day_reach), widths.days) + 1,
        )
        amounts = range(
            bucket(net_of(at.amount_minor, amount_reach), widths.amount_minor),
            bucket(total(at.amount_minor, amount_reach), widths.amount_minor) + 1,
        )
        found = [
            item
            for day_index in days
            for amount_index in amounts
            for position, item in self._blocks.get((at.currency, day_index, amount_index), ())
            if within(position.amount_minor, at.amount_minor, amount_reach)
            and days_apart(position.day, at.day) <= day_reach
        ]
        return sorted(found, key=self._key)
