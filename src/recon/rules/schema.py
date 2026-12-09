"""Pydantic models for a gateway rule file.

Nothing has a default value: every rate, tolerance and window is stated in the
file or the file is refused. Numbers are strict integers, so ``200.0``, ``"200"``
and ``true`` are all errors.
"""

from __future__ import annotations

from datetime import date, time
from enum import StrEnum
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from recon.money import RoundMode, format_amount

NonNegative = Annotated[StrictInt, Field(ge=0)]
Positive = Annotated[StrictInt, Field(ge=1)]
Name = Annotated[StrictStr, Field(min_length=1)]


class TaxBase(StrEnum):
    FEE = "fee"
    GROSS = "gross"


class AppliedAt(StrEnum):
    PER_TRANSACTION = "per_transaction"
    PER_PAYOUT = "per_payout"


class LagCalendar(StrEnum):
    BUSINESS = "business"
    CALENDAR = "calendar"


class Cause(StrEnum):
    """The break taxonomy of DESIGN.md, and UNCLASSIFIED for a break that matches none of it.

    UNCLASSIFIED is a valid and expected outcome of classification, not a failure:
    the engine does not guess a cause its arithmetic cannot support.
    """

    FEE = "FEE"
    FEE_TAX = "FEE_TAX"
    REFUND_PARTIAL = "REFUND_PARTIAL"
    CHARGEBACK = "CHARGEBACK"
    TIMING_CUTOFF = "TIMING_CUTOFF"
    TIMING_BANK = "TIMING_BANK"
    FX_RATE = "FX_RATE"
    ROUNDING = "ROUNDING"
    DUPLICATE = "DUPLICATE"
    BANK_CHARGE = "BANK_CHARGE"
    UNIDENTIFIED = "UNIDENTIFIED"
    UNCLASSIFIED = "UNCLASSIFIED"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RuleSetHeader(_Strict):
    id: Name
    version: Name
    currency: Annotated[StrictStr, Field(pattern=r"^[A-Z]{3}$")]
    minor_unit_scale: Positive

    @field_validator("minor_unit_scale")
    @classmethod
    def _power_of_ten(cls, value: int) -> int:
        format_amount(0, value)  # money refuses any other scale
        return value


class AppliesTo(_Strict):
    """Which transactions a fee rule covers. An absent field is unconstrained."""

    instrument: tuple[str, ...] | None = None
    scope: tuple[str, ...] | None = None

    @field_validator("instrument", "scope", mode="before")
    @classmethod
    def _names(cls, value: object) -> tuple[str, ...]:
        # Runs only for keys present in the file, so a blank "scope:" is an
        # error rather than a silently unconstrained rule.
        items = [value] if isinstance(value, str) else value
        if (
            not isinstance(items, list | tuple)
            or not items
            or not all(isinstance(item, str) and item.strip() for item in items)
        ):
            raise ValueError("expected a name or a non-empty list of names")
        return tuple(sorted({item.strip().casefold() for item in items}))


class Tax(_Strict):
    rate_bps: NonNegative
    base: TaxBase  # no default, so nobody guesses


class Rounding(_Strict):
    mode: RoundMode
    unit_minor: Positive
    applied_at: AppliedAt


class FeeRule(_Strict):
    applies_to: AppliesTo
    rate_bps: NonNegative
    fixed_minor: NonNegative
    tax: Tax
    rounding: Rounding


class Chargeback(_Strict):
    """The penalty a chargeback carries on top of reversing the capture."""

    fixed_fee_minor: NonNegative
    tax: Tax
    rounding: Rounding


class SettlementRules(_Strict):
    cutoff_local: time
    timezone: Name
    lag_days: NonNegative
    lag_calendar: LagCalendar
    holidays_ref: Name

    @field_validator("cutoff_local", mode="before")
    @classmethod
    def _quoted_time(cls, value: object) -> time:
        # Unquoted 23:00 is the integer 1380 in YAML, which would otherwise be
        # read as 00:23.
        if isinstance(value, time):
            return value
        if not isinstance(value, str):
            raise ValueError('write the cutoff as a quoted "HH:MM" string')
        return time.fromisoformat(value)

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value


class ExactIdTolerance(_Strict):
    amount_minor: NonNegative


class AmountDateTolerance(_Strict):
    amount_minor: NonNegative
    amount_bps: NonNegative
    date_days: NonNegative


class GroupingTolerance(_Strict):
    residual_minor_per_member: NonNegative
    residual_minor_total: NonNegative
    max_members: Positive


class Tolerances(_Strict):
    exact_id: ExactIdTolerance
    amount_date: AmountDateTolerance
    grouping: GroupingTolerance
    rounding_absorb_minor: NonNegative


class Fx(_Strict):
    rate_source: Literal["gateway_report"]
    book_rate_field: Name
    rate_tolerance_bps: NonNegative
    rounding: RoundMode  # how card-currency units times a rate become settlement minor units


class BankCharge(_Strict):
    """What counts as a bank charge: a small debit on the statement with no counterpart."""

    max_abs_minor: Positive


class AutoResolve(_Strict):
    cause: Cause
    max_abs_minor: NonNegative | None = None
    requires: Literal["exact_formula_match"] | None = None

    @model_validator(mode="after")
    def _one_condition(self) -> Self:
        if (self.max_abs_minor is None) == (self.requires is None):
            raise ValueError("give exactly one of max_abs_minor or requires")
        return self


class RequireApproval(_Strict):
    causes: tuple[Cause, ...]


class Policy(_Strict):
    auto_resolve: tuple[AutoResolve, ...]
    require_approval: RequireApproval
    escalate_after_days: NonNegative

    @model_validator(mode="after")
    def _each_cause_once(self) -> Self:
        automatic = [rule.cause for rule in self.auto_resolve]
        approval = list(self.require_approval.causes)
        listed = automatic + approval
        repeated = sorted({cause.value for cause in listed if listed.count(cause) > 1})
        if repeated:
            raise ValueError(f"cause(s) listed more than once: {', '.join(repeated)}")
        return self


class RuleFile(_Strict):
    """A rule file as written."""

    rule_set: RuleSetHeader
    fees: Annotated[tuple[FeeRule, ...], Field(min_length=1)]
    chargeback: Chargeback
    bank_charge: BankCharge
    settlement: SettlementRules
    tolerances: Tolerances
    fx: Fx
    policy: Policy


class RuleSet(RuleFile):
    """A rule file with everything it refers to pulled in."""

    holidays: tuple[date, ...]
