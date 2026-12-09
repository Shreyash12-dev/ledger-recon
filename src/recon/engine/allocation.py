"""Allocation: one record's amount spread over the groups that use it, and its two laws.

A match group holds members with an ``allocated_minor`` each, so one record can
belong to several groups with its amount split between them: a refund deducted
from two payouts, a payout credited by two bank lines. Two conservation laws
keep that honest, and :func:`check_allocations` states them as code:

1. For any record, the allocations on a leg, per role, never exceed its own
   amount for that role, and never take the opposite sign.
2. For any grouping-stage group, the residual its members leave is the residual
   it states, and is within the grouping tolerance.

The same two laws are asserted against the database before a run commits
(``recon.run.allocation_check``); this module is the pure statement of them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from recon.engine.model import Group, Leg, RecordType, Role, Stage
from recon.engine.records import (
    AnyRecord,
    BankRecord,
    GatewayRecord,
    LedgerRecord,
    PayoutRecord,
    Records,
)
from recon.money import allowance, fits_within, net_of, take_toward, total, within
from recon.rules.schema import RuleSet


def grouping_tolerance(rules: RuleSet, members: int) -> int:
    """The residual a group of ``members`` may leave: per member, capped by the total.

    Per-transaction rounding lets each member be a little off, so a payout of
    400 can legitimately miss a naive sum by more than a payout of 4 can.
    """
    grouping = rules.tolerances.grouping
    return allowance(grouping.residual_minor_per_member, members, grouping.residual_minor_total)


# --- greedy splitting ------------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
    """Somewhere part of a whole can go, and how much room it has (signed)."""

    natural_key: str
    available_minor: int


@dataclass(frozen=True)
class Split:
    allocations: tuple[tuple[str, int], ...]  # (slot natural key, allocated), in key order
    remaining_minor: int  # what was not placed


def allocate_greedy(whole_minor: int, slots: Iterable[Slot], tolerance_minor: int) -> Split:
    """Place ``whole_minor`` into ``slots`` in natural-key order, filling each in turn.

    A slot of the opposite sign is skipped: a refund never fills a credit. It
    stops as soon as what remains is within ``tolerance_minor`` of nothing. Each
    slot receives at most one allocation, and never more than it has room for.
    """
    remaining = whole_minor
    placed: list[tuple[str, int]] = []
    for slot in sorted(slots, key=lambda s: s.natural_key):
        if within(remaining, 0, tolerance_minor):
            break
        take = take_toward(remaining, slot.available_minor)
        if take:
            placed.append((slot.natural_key, take))
            remaining = net_of(remaining, take)
    return Split(tuple(placed), remaining)


# --- the invariants ---------------------------------------------------------------------


class ViolationKind(StrEnum):
    OVER_ALLOCATED = "over_allocated"
    UNKNOWN_RECORD = "unknown_record"
    RESIDUAL_OUTSIDE_TOLERANCE = "residual_outside_tolerance"
    RESIDUAL_MISSTATED = "residual_misstated"


@dataclass(frozen=True)
class Violation:
    kind: ViolationKind
    leg: Leg
    subject: str  # a record's natural key, or a group's fingerprint
    detail: Mapping[str, int | str] = field(default_factory=dict)


_TYPES: Mapping[type[AnyRecord], RecordType] = {
    LedgerRecord: RecordType.LEDGER,
    GatewayRecord: RecordType.GATEWAY_TXN,
    PayoutRecord: RecordType.PAYOUT,
    BankRecord: RecordType.BANK,
}

LEFT_TYPE: Mapping[Leg, RecordType] = {
    Leg.LEDGER_GATEWAY: RecordType.LEDGER,
    Leg.PAYOUT_BANK: RecordType.PAYOUT,
    Leg.GATEWAY_PAYOUT: RecordType.PAYOUT,
}


def capacity(leg: Leg, record: AnyRecord, role: Role) -> int | None:  # noqa: PLR0911 -- a table
    """The amount of ``record`` that ``role`` can allocate on ``leg``; None if it has none.

    The SQL check in ``recon.run.allocation_check`` mirrors this table.
    """
    match record, leg, role:
        case LedgerRecord(), Leg.LEDGER_GATEWAY, Role.PRINCIPAL:
            return record.amount_minor
        case GatewayRecord(), Leg.LEDGER_GATEWAY, Role.PRINCIPAL:
            return record.gross_minor
        case GatewayRecord(), Leg.LEDGER_GATEWAY, Role.FEE:
            return record.fee_minor
        case GatewayRecord(), Leg.LEDGER_GATEWAY, Role.TAX:
            return record.tax_minor
        case GatewayRecord(), Leg.GATEWAY_PAYOUT, Role.PRINCIPAL:
            return record.net_minor
        case PayoutRecord(), Leg.PAYOUT_BANK | Leg.GATEWAY_PAYOUT, Role.PRINCIPAL:
            return record.net_minor
        case PayoutRecord(), Leg.PAYOUT_BANK, Role.FEE:
            return record.fee_minor
        case PayoutRecord(), Leg.PAYOUT_BANK, Role.TAX:
            return record.tax_minor
        case PayoutRecord(), Leg.PAYOUT_BANK, Role.ADJUSTMENT:
            return record.adjustment_minor
        case BankRecord(), Leg.PAYOUT_BANK, Role.PRINCIPAL:
            return record.amount_minor
    return None


def group_residual(group: Group) -> int:
    """The left principal less the right principal, from the members themselves."""
    left = LEFT_TYPE[group.leg]
    principals = [m for m in group.members if m.role is Role.PRINCIPAL]
    return net_of(
        total(*(m.allocated_minor for m in principals if m.record_type is left)),
        *(m.allocated_minor for m in principals if m.record_type is not left),
    )


def right_member_count(group: Group) -> int:
    left = LEFT_TYPE[group.leg]
    return sum(m.role is Role.PRINCIPAL and m.record_type is not left for m in group.members)


def _index(records: Records) -> dict[str, AnyRecord]:
    every: list[AnyRecord] = [*records.ledger, *records.gateway, *records.payouts, *records.bank]
    return {r.natural_key: r for r in every}


def _over_allocations(groups: Iterable[Group], records: Records) -> list[Violation]:
    known = _index(records)
    rows: dict[tuple[Leg, str, Role, RecordType], list[int]] = {}
    for group in groups:
        for member in group.members:
            key = (group.leg, member.natural_key, member.role, member.record_type)
            rows.setdefault(key, []).append(member.allocated_minor)
    found: list[Violation] = []
    for (leg, natural_key, role, record_type), allocated in sorted(rows.items()):
        record = known.get(natural_key)
        amount = None
        if record is not None and _TYPES[type(record)] is record_type:
            amount = capacity(leg, record, role)
        if amount is None:
            detail = {"record_type": record_type.value, "role": role.value}
            found.append(Violation(ViolationKind.UNKNOWN_RECORD, leg, natural_key, detail))
            continue
        summed = total(*allocated)
        if not fits_within(summed, amount) or not all(fits_within(a, amount) for a in allocated):
            found.append(
                Violation(
                    ViolationKind.OVER_ALLOCATED,
                    leg,
                    natural_key,
                    {"role": role.value, "allocated_minor": summed, "amount_minor": amount},
                )
            )
    return found


def _residuals(groups: Iterable[Group], rules: RuleSet) -> list[Violation]:
    found: list[Violation] = []
    for group in sorted(groups, key=lambda g: g.fingerprint):
        if group.stage is not Stage.GROUPING:
            continue
        residual = group_residual(group)
        if residual != group.residual_minor:
            found.append(
                Violation(
                    ViolationKind.RESIDUAL_MISSTATED,
                    group.leg,
                    group.fingerprint,
                    {"residual_minor": residual, "stated_minor": group.residual_minor},
                )
            )
        tolerance = grouping_tolerance(rules, right_member_count(group))
        if not within(residual, 0, tolerance):
            found.append(
                Violation(
                    ViolationKind.RESIDUAL_OUTSIDE_TOLERANCE,
                    group.leg,
                    group.fingerprint,
                    {"residual_minor": residual, "tolerance_minor": tolerance},
                )
            )
    return found


def check_allocations(
    groups: Iterable[Group], records: Records, rules: RuleSet
) -> tuple[Violation, ...]:
    """Every breach of the two allocation laws among ``groups``; empty when there is none."""
    groups = list(groups)
    return (*_over_allocations(groups, records), *_residuals(groups, rules))
