"""When a gateway is expected to credit a capture, from the rule set's settlement section.

A capture after the local cutoff joins the next day's cycle. The cycle is
credited ``lag_days`` later, counted in business days (weekends and the rule
set's holidays skipped) or in calendar days, as ``lag_calendar`` says.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from recon.clock import add_days, business_days_after, is_after_cutoff
from recon.rules.schema import LagCalendar, RuleSet


def credit_date(captured_at: datetime, rules: RuleSet) -> date:
    """The date a capture at the UTC instant ``captured_at`` is expected to be credited."""
    settlement = rules.settlement
    if captured_at.tzinfo is None:
        raise ValueError(f"naive datetime {captured_at!r}: a UTC instant is needed")
    local = captured_at.astimezone(ZoneInfo(settlement.timezone))
    cycle = local.date()
    if is_after_cutoff(local, settlement.cutoff_local):
        cycle = add_days(cycle, 1)
    if settlement.lag_calendar is LagCalendar.CALENDAR:
        return add_days(cycle, settlement.lag_days)
    return business_days_after(cycle, settlement.lag_days, set(rules.holidays))
