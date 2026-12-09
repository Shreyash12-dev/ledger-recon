"""When a gateway is expected to credit, from the rule set's settlement section.

A capture after the local cutoff joins the next day's cycle. The cycle is
credited ``lag_days`` later, counted in business days (weekends and the rule
set's holidays skipped) or in calendar days, as ``lag_calendar`` says. The same
lag is how long a credit that is due may take to show on the bank statement.
"""

from __future__ import annotations

from datetime import date, datetime

from recon.clock import add_days, business_days_after, is_after_cutoff, to_local
from recon.rules.schema import LagCalendar, RuleSet


def _lag_after(day: date, rules: RuleSet) -> date:
    """``day`` moved on by the settlement lag, in the rule set's calendar."""
    settlement = rules.settlement
    if settlement.lag_calendar is LagCalendar.CALENDAR:
        return add_days(day, settlement.lag_days)
    return business_days_after(day, settlement.lag_days, set(rules.holidays))


def credit_date(captured_at: datetime, rules: RuleSet) -> date:
    """The date a capture at the UTC instant ``captured_at`` is expected to be credited."""
    settlement = rules.settlement
    local = to_local(captured_at, settlement.timezone)
    cycle = local.date()
    if is_after_cutoff(local, settlement.cutoff_local):
        cycle = add_days(cycle, 1)
    return _lag_after(cycle, rules)


def credit_deadline(due: date, rules: RuleSet) -> date:
    """The last day a credit due on ``due`` may still be arriving: ``due`` plus the lag."""
    return _lag_after(due, rules)
