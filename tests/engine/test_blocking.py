"""Candidate blocking: find counterparts without scanning everything, and miss none."""

import random
from datetime import date, timedelta

from engine_factories import RULES, with_tolerances

from recon.engine.blocking import BlockIndex, Position, Widths, widths_for

DAY = date(2026, 12, 1)
WIDTHS = Widths(amount_minor=100, days=2)


def index(*entries: tuple[str, Position]) -> BlockIndex[str]:
    return BlockIndex(((pos, key) for key, pos in entries), WIDTHS, key=lambda k: k)


def at(amount: int, day: date = DAY, currency: str = "INR") -> Position:
    return Position(currency=currency, day=day, amount_minor=amount)


def test_widths_come_from_the_tolerance_config() -> None:
    widths = widths_for(RULES)
    assert widths.amount_minor == RULES.tolerances.amount_date.amount_minor
    assert widths.days == RULES.tolerances.amount_date.date_days


def test_widths_are_never_zero() -> None:
    widths = widths_for(with_tolerances(floor_minor=0, days=0))
    assert widths == Widths(amount_minor=1, days=1)


def test_a_counterpart_just_over_a_bucket_boundary_is_found() -> None:
    # 199 is in bucket 1 and 201 in bucket 2: a same-bucket lookup misses it.
    blocks = index(("upper", at(201)))
    assert blocks.candidates(at(199), amount_reach=100, day_reach=0) == ["upper"]


def test_a_counterpart_just_under_a_bucket_boundary_is_found() -> None:
    blocks = index(("lower", at(198)))
    assert blocks.candidates(at(200), amount_reach=100, day_reach=0) == ["lower"]


def test_a_reach_wider_than_one_bucket_covers_every_bucket_in_range() -> None:
    blocks = index(("far", at(51_000)), ("too_far", at(51_001)))
    assert blocks.candidates(at(50_000), amount_reach=1_000, day_reach=0) == ["far"]


def test_candidates_are_exactly_those_within_reach() -> None:
    blocks = index(*((f"k{n:06d}", at(n)) for n in range(0, 2_000, 7)))
    found = blocks.candidates(at(1_000), amount_reach=30, day_reach=0)
    expected = [f"k{n:06d}" for n in range(0, 2_000, 7) if abs(n - 1_000) <= 30]
    assert found == expected


def test_dates_within_reach_are_found_across_a_bucket_boundary() -> None:
    later = DAY + timedelta(days=2)
    blocks = index(("later", at(500, later)), ("much_later", at(500, DAY + timedelta(days=3))))
    assert blocks.candidates(at(500), amount_reach=0, day_reach=2) == ["later"]


def test_currency_separates_blocks() -> None:
    blocks = index(("inr", at(500)), ("usd", at(500, currency="USD")))
    assert blocks.candidates(at(500, currency="USD"), amount_reach=0, day_reach=0) == ["usd"]


def test_candidates_come_in_natural_key_order_whatever_the_insert_order() -> None:
    keys = [f"gw:razorpay:pay_{n:04d}" for n in range(200)]
    shuffled = keys[:]
    random.Random(3).shuffle(shuffled)  # noqa: S311 -- a reproducible shuffle
    blocks = index(*((k, at(1_000 + n % 50)) for n, k in enumerate(shuffled)))
    found = blocks.candidates(at(1_025), amount_reach=100, day_reach=0)
    assert found == sorted(found)
    assert len(found) == len(set(found)) == 200


def test_a_lookup_does_not_return_the_whole_table() -> None:
    # 10,000 records spread over 1,00,000.00: a lookup sees its neighbourhood only.
    blocks = index(*((f"k{n:05d}", at(n * 1_000)) for n in range(10_000)))
    found = blocks.candidates(at(5_000_000), amount_reach=1_000, day_reach=2)
    assert found == ["k04999", "k05000", "k05001"]
