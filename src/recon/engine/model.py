"""What the cascade produces: match groups with allocated members, and evidence.

A match group is a small weighted bipartite graph, not a pair of ids. Each
member allocates part of one record to the group under a role:

* ``principal``: the amount compared across the leg. For ledger to gateway
  that is the ledger amount and the gateway gross; for payout to bank, the
  payout net and the bank amount. Each is in its own record's units, so an FX
  ledger row is allocated in the card currency.
* ``fee`` and ``tax``: what the gateway withheld, as it reported it.
* ``adjustment``: a payout's refunds and other deductions, as reported.

On the ``gateway_payout`` leg a payout's principal is its net and each
transaction's principal is its net, or the part of it a split allocates here.

``residual_minor`` is the left principal less the right principal, in the
settlement currency. The left side is the ledger on ``ledger_gateway`` and the
payout on the other two legs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from recon.engine.fingerprint import group_fingerprint
from recon.rules.schema import RuleSet


class Leg(StrEnum):
    LEDGER_GATEWAY = "ledger_gateway"
    PAYOUT_BANK = "payout_bank"
    GATEWAY_PAYOUT = "gateway_payout"  # which transactions make up a payout


class Stage(StrEnum):
    EXACT = "exact"
    TOLERANCE = "tolerance"
    GROUPING = "grouping"


class Role(StrEnum):
    PRINCIPAL = "principal"
    FEE = "fee"
    TAX = "tax"
    ADJUSTMENT = "adjustment"


class RecordType(StrEnum):
    """``match_member.record_type``."""

    LEDGER = "ledger"
    GATEWAY_TXN = "gateway_txn"
    PAYOUT = "payout"
    BANK = "bank"


class EvidenceKind(StrEnum):
    AMBIGUOUS_IDENTIFIER = "ambiguous_identifier"  # one id on several records
    AMBIGUOUS_CANDIDATES = "ambiguous_candidates"  # several candidates within tolerance
    AMOUNT_DISAGREES = "amount_disagrees"  # linked by id, amounts outside tolerance
    NO_EXPECTATION = "no_expectation"  # linked by id, but the rules give no figure
    MISMATCHED_RECORDS = "mismatched_records"  # linked by id, currency or event differs
    UNKNOWN_PAYOUT = "unknown_payout"  # transactions name a payout the report does not hold
    GROUPING_RESIDUAL = "grouping_residual"  # declared members leave a residual outside tolerance
    GROUPING_UNDETERMINED = "grouping_undetermined"  # no subset, or the search was refused
    GROUPING_AMBIGUOUS = "grouping_ambiguous"  # several subsets fit, or two payouts claim one
    SPLIT_UNBALANCED = "split_unbalanced"  # unassigned amounts and payout gaps do not agree
    SPLIT_BY_ORDER = "split_by_order"  # several wholes shared gaps: attribution is by key order


# Confidence is in thousandths, the scale of match_group.confidence numeric(4,3).
CONFIDENCE_SCALE = 1_000


class Confidence:
    """How sure each stage is of a group it makes, in thousandths.

    An identifier plus amounts agreeing with the rule file is certain. A
    tolerance match is one unambiguous candidate on amount and date alone. A
    declared grouping rests on the gateway's own references; a reconstruction
    on the only subset that fits; a split on an allocation by order.
    """

    EXACT = CONFIDENCE_SCALE
    DECLARED = CONFIDENCE_SCALE
    TOLERANCE = 900
    RECONSTRUCTED = 800
    SPLIT = 700


@dataclass(frozen=True, order=True)
class Member:
    record_type: RecordType
    natural_key: str
    role: Role
    allocated_minor: int


def _member_order(member: Member) -> tuple[str, str, int]:
    return (member.natural_key, member.role.value, member.allocated_minor)


@dataclass(frozen=True)
class Group:
    leg: Leg
    stage: Stage
    rule_set_id: str
    rule_version: str
    members: tuple[Member, ...]  # in natural key, then role order
    residual_minor: int
    confidence_permille: int
    fingerprint: str

    @property
    def status(self) -> str:
        """``matched`` with no residual; ``partial`` when one remains to be explained."""
        return "matched" if self.residual_minor == 0 else "partial"


def make_group(  # noqa: PLR0913 -- every argument is part of the group's identity or record
    leg: Leg,
    stage: Stage,
    rules: RuleSet,
    members: Iterable[Member],
    *,
    residual_minor: int,
    confidence_permille: int,
) -> Group:
    ordered = tuple(sorted(members, key=_member_order))
    header = rules.rule_set
    return Group(
        leg=leg,
        stage=stage,
        rule_set_id=header.id,
        rule_version=header.version,
        members=ordered,
        residual_minor=residual_minor,
        confidence_permille=confidence_permille,
        fingerprint=group_fingerprint(header.id, header.version, stage, ordered),
    )


@dataclass(frozen=True)
class Evidence:
    """Why a stage did not match something it looked at. Input to the break phase."""

    leg: Leg
    stage: Stage
    kind: EvidenceKind
    subjects: tuple[str, ...]  # natural keys, sorted
    candidates: tuple[str, ...] = ()  # natural keys, sorted
    detail: Mapping[str, int | str] = field(default_factory=dict)
