"""When a capture is expected to be credited: cutoff, lag and calendar from the rule set."""

from datetime import UTC, date, datetime
from pathlib import Path

from recon.rules.loader import load_rule_set
from recon.rules.schema import LagCalendar, RuleSet
from recon.rules.settlement import credit_date

CONFIG = Path(__file__).resolve().parents[2] / "config"
RULES = load_rule_set(CONFIG / "gateways" / "razorpay.yaml", CONFIG)


def utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def with_calendar(rules: RuleSet, calendar: LagCalendar) -> RuleSet:
    settlement = rules.settlement.model_copy(update={"lag_calendar": calendar})
    return rules.model_copy(update={"settlement": settlement})


def test_a_capture_before_the_cutoff_settles_lag_business_days_later() -> None:
    # 12:00 IST on Tuesday 1 December; two business days on is Thursday.
    assert credit_date(utc(1, 6, 30), RULES) == date(2026, 12, 3)


def test_a_capture_after_the_cutoff_belongs_to_the_next_cycle() -> None:
    # 23:30 IST on 1 December is after the 23:00 cutoff.
    assert credit_date(utc(1, 18, 0), RULES) == date(2026, 12, 4)


def test_a_capture_at_exactly_the_cutoff_belongs_to_the_current_cycle() -> None:
    assert credit_date(utc(1, 17, 30), RULES) == date(2026, 12, 3)


def test_the_local_date_decides_the_cycle_not_the_utc_date() -> None:
    # 00:10 IST on 2 December is still 1 December in UTC.
    assert credit_date(utc(1, 18, 40), RULES) == date(2026, 12, 4)


def test_weekends_and_holidays_are_skipped() -> None:
    assert credit_date(utc(4, 6, 30), RULES) == date(2026, 12, 8)  # Friday to Tuesday
    assert credit_date(utc(23, 6, 30), RULES) == date(2026, 12, 28)  # over Christmas


def test_a_calendar_lag_counts_every_day() -> None:
    rules = with_calendar(RULES, LagCalendar.CALENDAR)
    assert credit_date(utc(4, 6, 30), rules) == date(2026, 12, 6)


# --- how long a credit may take to arrive -----------------------------------------------


def test_a_credit_due_on_a_day_may_arrive_lag_business_days_later() -> None:
    from recon.rules.settlement import credit_deadline  # noqa: PLC0415

    assert credit_deadline(date(2026, 12, 3), RULES) == date(2026, 12, 7)  # Thu to Mon
    assert credit_deadline(date(2026, 12, 23), RULES) == date(2026, 12, 28)  # over Christmas


def test_a_calendar_lag_counts_every_day_for_a_deadline_too() -> None:
    from recon.rules.settlement import credit_deadline  # noqa: PLC0415

    rules = with_calendar(RULES, LagCalendar.CALENDAR)
    assert credit_deadline(date(2026, 12, 3), rules) == date(2026, 12, 5)
