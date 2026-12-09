"""What a capture should settle at. The only place rate values are read.

All arithmetic is delegated to ``recon.money``.
"""

from __future__ import annotations

from dataclasses import dataclass

from recon.money import RoundMode, apply_bps_to_unit, net_of, total
from recon.rules.loader import resolve_fee_rule
from recon.rules.schema import AppliedAt, RuleSet, TaxBase


class SettlementError(ValueError):
    """No per-transaction expectation can be computed for this input."""


@dataclass(frozen=True)
class ChargebackCharge:
    """What a chargeback debits on top of the reversed capture. Amounts are minor units."""

    fee: int  # the fixed chargeback fee
    tax: int
    tax_bps_used: int
    tax_base: TaxBase


@dataclass(frozen=True)
class Settlement:
    """An expected settlement, broken into its parts. Amounts are minor units."""

    gross: int
    fee: int  # rate part plus any fixed part
    tax: int
    net: int  # gross - fee - tax
    fee_bps_used: int
    tax_bps_used: int
    tax_base: TaxBase
    rounding_mode: RoundMode


def expected_settlement(
    gross_minor: int, instrument: str | None, scope: str | None, rules: RuleSet
) -> Settlement:
    """Fee, tax and net for one capture of ``gross_minor`` in the settlement currency.

    The fee rule is chosen by ``resolve_fee_rule``. The fee is the rate applied to
    gross, rounded to the rule's unit, plus the fixed part; tax applies to that fee
    or to gross, as ``tax.base`` says, with the same rounding.

    Raises ``SettlementError`` for a negative gross (whether a refund returns its
    fee is not something the rule file states) and for a rule that rounds
    ``per_payout`` (there is no per-transaction figure to expect).
    """
    if gross_minor < 0:
        raise SettlementError(f"negative gross {gross_minor}: expected_settlement is for captures")
    rule = resolve_fee_rule(rules, instrument, scope)
    if rule.rounding.applied_at is AppliedAt.PER_PAYOUT:
        raise SettlementError(
            "the fee rule rounds per_payout, so no per-transaction figure can be expected"
        )
    mode, unit = rule.rounding.mode, rule.rounding.unit_minor
    fee = total(apply_bps_to_unit(gross_minor, rule.rate_bps, mode, unit), rule.fixed_minor)
    taxed = fee if rule.tax.base is TaxBase.FEE else gross_minor
    tax = apply_bps_to_unit(taxed, rule.tax.rate_bps, mode, unit)
    return Settlement(
        gross=gross_minor,
        fee=fee,
        tax=tax,
        net=net_of(gross_minor, fee, tax),
        fee_bps_used=rule.rate_bps,
        tax_bps_used=rule.tax.rate_bps,
        tax_base=rule.tax.base,
        rounding_mode=mode,
    )


def expected_chargeback(original_gross_minor: int, rules: RuleSet) -> ChargebackCharge:
    """The fixed fee and the tax on it that a chargeback of ``original_gross_minor`` carries.

    The tax is on the fee or on the reversed capture, as ``chargeback.tax.base``
    says. The debit is then the capture plus both. Raises ``ValueError`` unless
    ``original_gross_minor`` is positive: a chargeback reverses a capture.
    """
    if original_gross_minor <= 0:
        raise ValueError(f"a chargeback reverses a positive capture, got {original_gross_minor}")
    charge = rules.chargeback
    fee = charge.fixed_fee_minor
    taxed = fee if charge.tax.base is TaxBase.FEE else original_gross_minor
    tax = apply_bps_to_unit(
        taxed, charge.tax.rate_bps, charge.rounding.mode, charge.rounding.unit_minor
    )
    return ChargebackCharge(
        fee=fee, tax=tax, tax_bps_used=charge.tax.rate_bps, tax_base=charge.tax.base
    )
