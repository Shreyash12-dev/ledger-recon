"""The two legs of reconciliation, and what each compares.

DESIGN.md: "ledger against gateway, per transaction, and gateway payout against
bank credit, in aggregate". A leg tells the stages how to join its two sides by
identifier, how to check a pair the identifier joined, and where each record
sits for an amount-and-date comparison. The stages themselves are generic.
"""

from __future__ import annotations

from typing import Protocol

from recon.clock import local_date
from recon.engine.blocking import Position
from recon.engine.model import (
    Confidence,
    Evidence,
    EvidenceKind,
    Group,
    Leg,
    Member,
    RecordType,
    Role,
    Stage,
    make_group,
)
from recon.engine.records import BankRecord, GatewayRecord, LedgerRecord, PayoutRecord
from recon.money import convert_bounds, gap_outside, net_of, total, within
from recon.rules.fees import SettlementError, expected_settlement
from recon.rules.loader import NoFeeRuleError
from recon.rules.schema import RuleSet


class Keyed(Protocol):
    @property
    def natural_key(self) -> str: ...


class LegSpec[L: Keyed, R: Keyed](Protocol):
    @property
    def leg(self) -> Leg: ...

    def left_ref(self, record: L) -> str | None:
        """The identifier this left record carries for its counterpart, if any."""
        ...

    def right_ref(self, record: R) -> str | None: ...

    def exact(self, left: L, right: R, rules: RuleSet) -> Group | Evidence:
        """A group if a pair joined by identifier agrees within ``exact_id``; why not, if not."""
        ...

    def left_position(self, record: L, rules: RuleSet) -> Position | None:
        """Amount, currency and day to compare on; None when there is nothing comparable."""
        ...

    def right_position(self, record: R, rules: RuleSet) -> Position | None: ...

    def compatible(self, left: L, right: R) -> bool:
        """Whether the two could describe the same money at all, amounts aside."""
        ...

    def tolerance_group(self, left: L, right: R, rules: RuleSet) -> Group: ...


def _keys(*records: Keyed) -> tuple[str, ...]:
    return tuple(sorted(r.natural_key for r in records))


def _disagrees(
    leg: Leg, kind: EvidenceKind, records: tuple[Keyed, ...], **detail: int | str
) -> Evidence:
    return Evidence(leg, Stage.EXACT, kind, _keys(*records), detail=dict(sorted(detail.items())))


# --- ledger to gateway ----------------------------------------------------------------


class LedgerGatewayLeg:
    leg = Leg.LEDGER_GATEWAY

    def left_ref(self, record: LedgerRecord) -> str | None:
        return record.gateway_ref

    def right_ref(self, record: GatewayRecord) -> str | None:
        return record.payment_id

    def exact(self, left: LedgerRecord, right: GatewayRecord, rules: RuleSet) -> Group | Evidence:
        """Match when the ledger amount is the gross and fee, tax and net are as the rules say.

        The ledger amount is compared with the gross in the settlement currency.
        An FX ledger row books card-currency units at its own rate; it agrees when
        the gross is a rounding of those units at that rate, under any mode, so
        the engine never picks a conversion rounding that no rule states.
        """
        pair = (left, right)
        if left.event_type != right.event_type or left.currency != right.currency:
            return _disagrees(
                self.leg, EvidenceKind.MISMATCHED_RECORDS, pair,
                ledger_event=left.event_type, gateway_event=right.event_type,
                ledger_currency=left.currency, gateway_currency=right.currency,
            )  # fmt: skip
        bounds = self._settled_bounds(left, right)
        if bounds is None:
            return _disagrees(
                self.leg, EvidenceKind.NO_EXPECTATION, pair,
                reason=f"no booked rate to convert {left.currency} to {right.settle_currency}",
            )  # fmt: skip
        tolerance = rules.tolerances.exact_id.amount_minor
        residual = net_of(0, gap_outside(right.gross_minor, *bounds))  # ledger less gross
        if not within(residual, 0, tolerance):
            return _disagrees(
                self.leg, EvidenceKind.AMOUNT_DISAGREES, pair,
                ledger_minor=left.amount_minor, gross_minor=right.gross_minor,
                residual_minor=residual,
            )  # fmt: skip
        try:
            expected = expected_settlement(right.gross_minor, right.instrument, right.scope, rules)
        except (SettlementError, NoFeeRuleError) as exc:
            return _disagrees(self.leg, EvidenceKind.NO_EXPECTATION, pair, reason=str(exc))
        reported = (right.fee_minor, right.tax_minor, right.net_minor)
        wanted = (expected.fee, expected.tax, expected.net)
        if not all(within(r, w, tolerance) for r, w in zip(reported, wanted, strict=True)):
            return _disagrees(
                self.leg, EvidenceKind.AMOUNT_DISAGREES, pair,
                gross_minor=right.gross_minor,
                reported_fee_minor=right.fee_minor, expected_fee_minor=expected.fee,
                reported_tax_minor=right.tax_minor, expected_tax_minor=expected.tax,
                reported_net_minor=right.net_minor, expected_net_minor=expected.net,
            )  # fmt: skip
        return make_group(
            self.leg,
            Stage.EXACT,
            rules,
            self._members(left, right),
            residual_minor=residual,
            confidence_permille=Confidence.EXACT,
        )

    @staticmethod
    def _settled_bounds(left: LedgerRecord, right: GatewayRecord) -> tuple[int, int] | None:
        """The settlement-currency values the ledger amount can stand for."""
        if left.currency == right.settle_currency:
            return left.amount_minor, left.amount_minor
        if left.booked_rate_bps is None:
            return None
        return convert_bounds(left.amount_minor, left.booked_rate_bps)

    @staticmethod
    def _members(left: LedgerRecord, right: GatewayRecord) -> tuple[Member, ...]:
        gateway = RecordType.GATEWAY_TXN
        return (
            Member(RecordType.LEDGER, left.natural_key, Role.PRINCIPAL, left.amount_minor),
            Member(gateway, right.natural_key, Role.PRINCIPAL, right.gross_minor),
            Member(gateway, right.natural_key, Role.FEE, right.fee_minor),
            Member(gateway, right.natural_key, Role.TAX, right.tax_minor),
        )

    def left_position(self, record: LedgerRecord, rules: RuleSet) -> Position | None:
        day = local_date(record.occurred_at, rules.settlement.timezone)
        return Position(record.currency, day, record.amount_minor)

    def right_position(self, record: GatewayRecord, rules: RuleSet) -> Position | None:
        # The gross is in the settlement currency. When the customer paid in
        # another, no ledger amount is comparable without a conversion.
        if record.currency != record.settle_currency:
            return None
        day = local_date(record.captured_at, rules.settlement.timezone)
        return Position(record.settle_currency, day, record.gross_minor)

    def compatible(self, left: LedgerRecord, right: GatewayRecord) -> bool:
        return left.event_type == right.event_type

    def tolerance_group(self, left: LedgerRecord, right: GatewayRecord, rules: RuleSet) -> Group:
        residual = net_of(left.amount_minor, right.gross_minor)
        members = self._members(left, right)
        return make_group(
            self.leg,
            Stage.TOLERANCE,
            rules,
            members,
            residual_minor=residual,
            confidence_permille=Confidence.TOLERANCE,
        )


# --- payout to bank -----------------------------------------------------------------------


class PayoutBankLeg:
    leg = Leg.PAYOUT_BANK

    def left_ref(self, record: PayoutRecord) -> str | None:
        return record.payout_ref

    def right_ref(self, record: BankRecord) -> str | None:
        return record.utr

    def exact(self, left: PayoutRecord, right: BankRecord, rules: RuleSet) -> Group | Evidence:
        """Match when the bank amount is the payout net and the payout's parts add up to it.

        ``expected_settlement`` is per transaction; whether a payout's members
        add up to its gross, fee and tax is the grouping stage's question.
        """
        pair = (left, right)
        if left.currency != right.currency:
            return _disagrees(
                self.leg, EvidenceKind.MISMATCHED_RECORDS, pair,
                payout_currency=left.currency, bank_currency=right.currency,
            )  # fmt: skip
        tolerance = rules.tolerances.exact_id.amount_minor
        parts = total(
            net_of(left.gross_minor, left.fee_minor, left.tax_minor), left.adjustment_minor
        )
        residual = net_of(left.net_minor, right.amount_minor)
        if not within(parts, left.net_minor, tolerance) or not within(residual, 0, tolerance):
            return _disagrees(
                self.leg, EvidenceKind.AMOUNT_DISAGREES, pair,
                payout_net_minor=left.net_minor, payout_parts_minor=parts,
                bank_minor=right.amount_minor, residual_minor=residual,
            )  # fmt: skip
        return make_group(
            self.leg,
            Stage.EXACT,
            rules,
            self._members(left, right),
            residual_minor=residual,
            confidence_permille=Confidence.EXACT,
        )

    @staticmethod
    def _members(left: PayoutRecord, right: BankRecord) -> tuple[Member, ...]:
        payout = RecordType.PAYOUT
        return (
            Member(payout, left.natural_key, Role.PRINCIPAL, left.net_minor),
            Member(payout, left.natural_key, Role.FEE, left.fee_minor),
            Member(payout, left.natural_key, Role.TAX, left.tax_minor),
            Member(payout, left.natural_key, Role.ADJUSTMENT, left.adjustment_minor),
            Member(RecordType.BANK, right.natural_key, Role.PRINCIPAL, right.amount_minor),
        )

    def left_position(self, record: PayoutRecord, rules: RuleSet) -> Position | None:
        day = record.expected_credit_date or local_date(
            record.initiated_at, rules.settlement.timezone
        )
        return Position(record.currency, day, record.net_minor)

    def right_position(self, record: BankRecord, rules: RuleSet) -> Position | None:
        return Position(record.currency, record.value_date, record.amount_minor)

    def compatible(self, left: PayoutRecord, right: BankRecord) -> bool:
        return True

    def tolerance_group(self, left: PayoutRecord, right: BankRecord, rules: RuleSet) -> Group:
        residual = net_of(left.net_minor, right.amount_minor)
        members = self._members(left, right)
        return make_group(
            self.leg,
            Stage.TOLERANCE,
            rules,
            members,
            residual_minor=residual,
            confidence_permille=Confidence.TOLERANCE,
        )


LEDGER_GATEWAY: LegSpec[LedgerRecord, GatewayRecord] = LedgerGatewayLeg()
PAYOUT_BANK: LegSpec[PayoutRecord, BankRecord] = PayoutBankLeg()
