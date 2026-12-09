"""The two allocation laws, asserted in Postgres before a run commits.

``recon.engine.allocation`` states the laws over the engine's own values. This
module asks the database the same questions about what is about to be
committed, set-wise, in two queries: a trigger per member row would be too slow
at a hundred thousand rows. A run that fails either check raises, and its
transaction rolls back with nothing stored.

1. Per leg, record and role, the allocations sum to no more than the record's
   own amount for that role, and no allocation has the opposite sign.
2. Per grouping-stage group, the residual its principal members leave equals
   the residual it states, and is within the grouping tolerance.

The amount each role draws on mirrors ``recon.engine.allocation.capacity``.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.orm import Session

from recon.engine.allocation import Violation, ViolationKind
from recon.engine.model import Leg
from recon.rules.schema import RuleSet

# How many violations an error message spells out; the rest are counted.
_SHOWN = 3


class AllocationInvariantError(RuntimeError):
    """The groups a run was about to commit break an allocation law."""

    def __init__(self, violations: Sequence[Violation]) -> None:
        self.violations = tuple(violations)
        shown = "; ".join(
            f"{v.kind.value} {v.subject} {dict(v.detail)}" for v in violations[:_SHOWN]
        )
        hidden = len(violations) - _SHOWN
        more = f" (and {hidden} more)" if hidden > 0 else ""
        super().__init__(f"{len(violations)} allocation violation(s): {shown}{more}")


_OVER_ALLOCATED = text(
    """
    with mine as (
        select id, leg from match_group where fingerprint = any(:fingerprints)
    ), allocated as (
        select g.leg, m.record_type, m.natural_key, m.role,
               sum(m.allocated_minor) as total_minor,
               min(m.allocated_minor) as least_minor,
               max(m.allocated_minor) as most_minor
        from match_member m join mine g on g.id = m.group_id
        group by g.leg, m.record_type, m.natural_key, m.role
    ), held as (
        select a.*,
            case
                when a.record_type = 'ledger' and a.leg = 'ledger_gateway'
                     and a.role = 'principal' then l.amount_minor
                when a.record_type = 'gateway_txn' and a.leg = 'ledger_gateway' then
                    case a.role when 'principal' then t.gross_minor when 'fee' then t.fee_minor
                                when 'tax' then t.tax_minor end
                when a.record_type = 'gateway_txn' and a.leg = 'gateway_payout'
                     and a.role = 'principal' then t.net_minor
                when a.record_type = 'payout' and a.leg = 'gateway_payout'
                     and a.role = 'principal' then p.net_minor
                when a.record_type = 'payout' and a.leg = 'payout_bank' then
                    case a.role when 'principal' then p.net_minor when 'fee' then p.fee_minor
                                when 'tax' then p.tax_minor
                                when 'adjustment' then p.adjustment_minor end
                when a.record_type = 'bank' and a.leg = 'payout_bank'
                     and a.role = 'principal' then b.amount_minor
            end as amount_minor
        from allocated a
        left join ledger_entry l on a.record_type = 'ledger' and l.natural_key = a.natural_key
        left join gateway_txn t on a.record_type = 'gateway_txn' and t.natural_key = a.natural_key
        left join gateway_payout p on a.record_type = 'payout' and p.natural_key = a.natural_key
        left join bank_line b on a.record_type = 'bank' and b.natural_key = a.natural_key
    )
    select leg, record_type, natural_key, role, total_minor, amount_minor
    from held
    where amount_minor is null
       or (amount_minor >= 0 and (least_minor < 0 or total_minor > amount_minor))
       or (amount_minor < 0 and (most_minor > 0 or total_minor < amount_minor))
       or (amount_minor = 0 and (least_minor <> 0 or most_minor <> 0))
    order by leg, natural_key, role
    """
)

_RESIDUALS = text(
    """
    with mine as (
        select id, fingerprint, leg, residual_minor from match_group
        where fingerprint = any(:fingerprints) and stage = 'grouping'
    ), sides as (
        select g.fingerprint, g.leg, g.residual_minor,
               coalesce(sum(m.allocated_minor) filter (where m.record_type = g.left_type), 0)
               - coalesce(sum(m.allocated_minor) filter (where m.record_type <> g.left_type), 0)
                   as computed_minor,
               count(*) filter (where m.record_type <> g.left_type) as right_members
        from (
            select mine.*,
                   case leg when 'ledger_gateway' then 'ledger' else 'payout' end as left_type
            from mine
        ) g
        join match_member m on m.group_id = g.id and m.role = 'principal'
        group by g.fingerprint, g.leg, g.residual_minor
    )
    select fingerprint, leg, residual_minor, computed_minor,
           least(:total_minor, :per_member_minor * right_members) as tolerance_minor
    from sides
    where computed_minor <> residual_minor
       or abs(computed_minor) > least(:total_minor, :per_member_minor * right_members)
    order by fingerprint
    """
)


def allocation_violations(
    session: Session, fingerprints: Sequence[str], rules: RuleSet
) -> list[Violation]:
    """Every breach of the two laws among the groups with these fingerprints."""
    if not fingerprints:
        return []
    found: list[Violation] = []
    params = {"fingerprints": list(fingerprints)}
    for row in session.execute(_OVER_ALLOCATED, params):
        if row.amount_minor is None:
            detail: dict[str, int | str] = {"record_type": row.record_type, "role": row.role}
            found.append(Violation(ViolationKind.UNKNOWN_RECORD, Leg(row.leg), row.natural_key,
                                   detail))  # fmt: skip
            continue
        found.append(
            Violation(
                ViolationKind.OVER_ALLOCATED,
                Leg(row.leg),
                row.natural_key,
                {"role": row.role, "allocated_minor": int(row.total_minor),
                 "amount_minor": int(row.amount_minor)},
            )
        )  # fmt: skip
    grouping = rules.tolerances.grouping
    residual_params = {
        **params,
        "total_minor": grouping.residual_minor_total,
        "per_member_minor": grouping.residual_minor_per_member,
    }
    for row in session.execute(_RESIDUALS, residual_params):
        computed, stated = int(row.computed_minor), int(row.residual_minor)
        if computed != stated:
            found.append(
                Violation(ViolationKind.RESIDUAL_MISSTATED, Leg(row.leg), row.fingerprint,
                          {"residual_minor": computed, "stated_minor": stated})
            )  # fmt: skip
        if abs(computed) > int(row.tolerance_minor):
            found.append(
                Violation(ViolationKind.RESIDUAL_OUTSIDE_TOLERANCE, Leg(row.leg), row.fingerprint,
                          {"residual_minor": computed, "tolerance_minor": int(row.tolerance_minor)})
            )  # fmt: skip
    return found


def assert_allocations(session: Session, fingerprints: Sequence[str], rules: RuleSet) -> None:
    """Raise ``AllocationInvariantError`` if the groups break either law."""
    violations = allocation_violations(session, fingerprints, rules)
    if violations:
        raise AllocationInvariantError(violations)
