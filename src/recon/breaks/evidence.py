"""Break evidence: every unmatched or partially matched amount after the last stage (FR-23).

A break is a connected set of records the cascade could not explain. A record is
*open* on a leg when no group on that leg took it, or when the group that did
still carries a residual. Open records are joined into one piece of evidence when
a stage's own findings say they were considered together: a shared identifier, a
pair that disagreed, candidates it could not choose between. Findings that are
only about one record, or that merely list candidates a search considered (a
payout's reconstruction can name two thousand), join nothing.

Each ``BreakEvidence`` carries what a classifier, and later an analyst, needs and
nothing it would have to recompute by searching: the subject records, the
findings that name them, each candidate considered and why it was refused, every
delta the stages observed, the groups the subjects did join, same-order records
outside the break, and the rule values in force.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, time
from enum import StrEnum
from typing import Any

from recon.clock import format_date
from recon.engine.cascade import CascadeResult
from recon.engine.model import Evidence, EvidenceKind, Group, Leg, RecordType, Role, Stage
from recon.engine.records import (
    AnyRecord,
    BankRecord,
    GatewayRecord,
    LedgerRecord,
    PayoutRecord,
    Records,
)
from recon.rules.loader import config_hash
from recon.rules.schema import RuleSet

# Findings whose subjects belong together. A finding about one record joins nothing, and
# the rest (a split that would not balance, a search that found nothing) are about
# records that each stand on their own.
JOINING = frozenset(
    {
        EvidenceKind.AMBIGUOUS_IDENTIFIER,
        EvidenceKind.AMOUNT_DISAGREES,
        EvidenceKind.NO_EXPECTATION,
        EvidenceKind.MISMATCHED_RECORDS,
        EvidenceKind.AMBIGUOUS_CANDIDATES,
        EvidenceKind.UNKNOWN_PAYOUT,
    }
)

# The rule values break classification can consult, by dotted path into the rule set.
CONSULTED = (
    "tolerances.exact_id.amount_minor",
    "tolerances.amount_date.amount_minor",
    "tolerances.amount_date.amount_bps",
    "tolerances.amount_date.date_days",
    "tolerances.grouping.residual_minor_per_member",
    "tolerances.grouping.residual_minor_total",
    "tolerances.grouping.max_members",
    "tolerances.rounding_absorb_minor",
    "bank_charge.max_abs_minor",
    "chargeback.fixed_fee_minor",
    "fx.rate_tolerance_bps",
    "fx.rounding",
    "settlement.cutoff_local",
    "settlement.timezone",
    "settlement.lag_days",
    "settlement.lag_calendar",
)


@dataclass(frozen=True)
class Rejection:
    """A record looked at as a counterpart of ``subject``, and why it was not accepted."""

    subject: str
    candidate: str
    stage: Stage
    reason: EvidenceKind


@dataclass(frozen=True)
class Delta:
    """An amount a stage observed while trying to explain the records. Minor units, signed."""

    name: str
    amount_minor: int


@dataclass(frozen=True)
class RuleValues:
    """The rule set a break was judged under, and the values it could have consulted."""

    rule_set_id: str
    rule_version: str
    config_hash: str
    values: tuple[tuple[str, int | str], ...]  # by dotted path, sorted


@dataclass(frozen=True)
class BreakEvidence:
    subjects: tuple[AnyRecord, ...]  # in natural-key order
    legs: tuple[Leg, ...]  # the legs on which a subject is open
    findings: tuple[Evidence, ...]  # stage evidence that names a subject
    rejections: tuple[Rejection, ...]
    deltas: tuple[Delta, ...]
    matched: tuple[Group, ...]  # groups a subject joined, on any leg, by fingerprint
    related: tuple[AnyRecord, ...]  # same order as a subject, not a subject themselves
    statement_end: date | None  # the latest value date on the bank statement
    rule_values: RuleValues

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(r.natural_key for r in self.subjects)

    @property
    def currency(self) -> str:
        """The currency a break's amount is in: the settlement currency where there is one.

        The gateway's, else the payout's, the bank's, and last the ledger's own.
        """
        if self.gateway:
            return self.gateway[0].settle_currency
        if self.payouts:
            return self.payouts[0].currency
        if self.bank:
            return self.bank[0].currency
        return self.ledger[0].currency

    @property
    def ledger(self) -> tuple[LedgerRecord, ...]:
        return tuple(r for r in self.subjects if isinstance(r, LedgerRecord))

    @property
    def gateway(self) -> tuple[GatewayRecord, ...]:
        return tuple(r for r in self.subjects if isinstance(r, GatewayRecord))

    @property
    def payouts(self) -> tuple[PayoutRecord, ...]:
        return tuple(r for r in self.subjects if isinstance(r, PayoutRecord))

    @property
    def bank(self) -> tuple[BankRecord, ...]:
        return tuple(r for r in self.subjects if isinstance(r, BankRecord))

    @property
    def partial_groups(self) -> tuple[Group, ...]:
        """Groups a subject joined that still carry a residual."""
        return tuple(g for g in self.matched if g.residual_minor != 0)


# --- which records are open --------------------------------------------------------------


def _partial_subjects(group: Group) -> list[str]:
    """The records a group's residual is open on.

    A payout's thousand members are not open because the payout is a little off; the
    payout is.
    """
    principals = [m for m in group.members if m.role is Role.PRINCIPAL]
    if group.leg is Leg.GATEWAY_PAYOUT:
        principals = [m for m in principals if m.record_type is RecordType.PAYOUT]
    return sorted({m.natural_key for m in principals})


def _open_legs(records: Records, groups: Sequence[Group]) -> dict[str, set[Leg]]:
    """For each open record, the legs on which it is open."""
    grouped: dict[Leg, set[str]] = {leg: set() for leg in Leg}
    for group in groups:
        grouped[group.leg].update(m.natural_key for m in group.members)
    sides: dict[Leg, tuple[Sequence[AnyRecord], Sequence[AnyRecord]]] = {
        Leg.LEDGER_GATEWAY: (records.ledger, records.gateway),
        Leg.PAYOUT_BANK: (records.payouts, records.bank),
        Leg.GATEWAY_PAYOUT: (records.payouts, records.gateway),
    }
    found: dict[str, set[Leg]] = {}
    for leg, (lefts, rights) in sides.items():
        for record in (*lefts, *rights):
            if record.natural_key not in grouped[leg]:
                found.setdefault(record.natural_key, set()).add(leg)
    for group in groups:
        if group.residual_minor != 0:
            for key in _partial_subjects(group):
                found.setdefault(key, set()).add(group.leg)
    return found


class _Components:
    """Disjoint sets of record keys. The smallest key is always the root, so it is stable."""

    def __init__(self, keys: Iterable[str]) -> None:
        self._parent = {key: key for key in keys}

    def find(self, key: str) -> str:
        root = key
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[key] != root:  # compress the path
            following = self._parent[key]
            self._parent[key] = root
            key = following
        return root

    def union(self, keys: Iterable[str]) -> None:
        present = [key for key in keys if key in self._parent]
        for other in present[1:]:
            a, b = self.find(present[0]), self.find(other)
            if a != b:
                self._parent[max(a, b)] = min(a, b)

    def groups(self) -> list[list[str]]:
        found: dict[str, list[str]] = {}
        for key in self._parent:
            found.setdefault(self.find(key), []).append(key)
        return sorted(sorted(keys) for keys in found.values())


def _joined_keys(finding: Evidence) -> tuple[str, ...]:
    if finding.kind is EvidenceKind.AMBIGUOUS_CANDIDATES:
        return (*finding.subjects, *finding.candidates)
    return finding.subjects if finding.kind in JOINING else ()


def _mentioned_keys(finding: Evidence) -> tuple[str, ...]:
    """The records a finding is attached to as evidence: its subjects, and rival candidates."""
    if finding.kind is EvidenceKind.AMBIGUOUS_CANDIDATES:
        return (*finding.subjects, *finding.candidates)
    return finding.subjects


# --- what is known about a break -----------------------------------------------------------


def _rejections(findings: Iterable[Evidence], keys: frozenset[str]) -> tuple[Rejection, ...]:
    found: set[Rejection] = set()
    for finding in findings:
        if finding.candidates:
            pairs = [(s, c) for s in finding.subjects for c in finding.candidates]
        else:
            pairs = list(itertools.combinations(finding.subjects, 2))
        found.update(
            Rejection(subject, candidate, finding.stage, finding.kind)
            for subject, candidate in pairs
            if subject in keys
        )
    return tuple(
        sorted(found, key=lambda r: (r.subject, r.candidate, r.stage.value, r.reason.value))
    )


def _deltas(findings: Iterable[Evidence], matched: Iterable[Group]) -> tuple[Delta, ...]:
    found: set[Delta] = set()
    for finding in findings:
        for name, value in finding.detail.items():
            if isinstance(value, int) and name.endswith("_minor"):
                found.add(Delta(f"{finding.stage.value}.{finding.kind.value}.{name}", value))
    for group in matched:
        if group.residual_minor != 0:
            name = f"{group.leg.value}.{group.stage.value}.residual_minor"
            found.add(Delta(name, group.residual_minor))
    return tuple(sorted(found, key=lambda d: (d.name, d.amount_minor)))


def _dig(root: object, path: str) -> object:
    node = root
    for part in path.split("."):
        node = getattr(node, part)
    return node


def _scalar(value: object) -> int | str:
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, time):
        return value.isoformat()
    if isinstance(value, int):
        return value
    return str(value)


def rule_values(rules: RuleSet) -> RuleValues:
    header = rules.rule_set
    values = sorted((path, _scalar(_dig(rules, path))) for path in CONSULTED)
    return RuleValues(header.id, header.version, config_hash(rules), tuple(values))


def _order_ref(record: AnyRecord) -> str | None:
    return record.order_ref if isinstance(record, LedgerRecord | GatewayRecord) else None


def _by_order(records: Records) -> dict[str, list[AnyRecord]]:
    found: dict[str, list[AnyRecord]] = {}
    with_order: tuple[LedgerRecord | GatewayRecord, ...] = (*records.ledger, *records.gateway)
    for record in with_order:
        if record.order_ref:
            found.setdefault(record.order_ref, []).append(record)
    return found


def build_break_evidence(
    records: Records, result: CascadeResult, rules: RuleSet
) -> tuple[BreakEvidence, ...]:
    """One ``BreakEvidence`` per connected set of open records, in natural-key order."""
    every: tuple[AnyRecord, ...] = (
        *records.ledger,
        *records.gateway,
        *records.payouts,
        *records.bank,
    )
    by_key: dict[str, AnyRecord] = {r.natural_key: r for r in every}
    open_legs = _open_legs(records, result.groups)

    components = _Components(open_legs)
    for finding in result.evidence:
        components.union(_joined_keys(finding))
    for group in result.groups:
        if group.residual_minor != 0:
            components.union(_partial_subjects(group))

    findings_of: dict[str, list[int]] = {}
    for index, finding in enumerate(result.evidence):
        for key in _mentioned_keys(finding):
            if key in open_legs:
                findings_of.setdefault(key, []).append(index)
    groups_of: dict[str, dict[str, Group]] = {}
    for group in result.groups:
        for member in group.members:
            groups_of.setdefault(member.natural_key, {})[group.fingerprint] = group

    orders = _by_order(records)
    statement_end = max((line.value_date for line in records.bank), default=None)
    values = rule_values(rules)

    built: list[BreakEvidence] = []
    for keys in components.groups():
        keyset = frozenset(keys)
        findings = tuple(
            result.evidence[i]
            for i in sorted({i for key in keys for i in findings_of.get(key, ())})
        )
        matched = tuple(
            sorted(
                {
                    g.fingerprint: g for key in keys for g in groups_of.get(key, {}).values()
                }.values(),
                key=lambda g: g.fingerprint,
            )
        )
        related = {
            other.natural_key: other
            for key in keys
            for other in orders.get(_order_ref(by_key[key]) or "", ())
            if other.natural_key not in keyset
        }
        built.append(
            BreakEvidence(
                subjects=tuple(by_key[key] for key in keys),
                legs=tuple(leg for leg in Leg if any(leg in open_legs[key] for key in keys)),
                findings=findings,
                rejections=_rejections(findings, keyset),
                deltas=_deltas(findings, matched),
                matched=matched,
                related=tuple(related[key] for key in sorted(related)),
                statement_end=statement_end,
                rule_values=values,
            )
        )
    return tuple(built)


# --- as stored ---------------------------------------------------------------------------


def evidence_payload(evidence: BreakEvidence) -> dict[str, Any]:
    """The evidence as plain JSON. A candidate appears once, in ``rejections``, not per finding."""
    values = evidence.rule_values
    return {
        "subjects": list(evidence.keys),
        "legs": [leg.value for leg in evidence.legs],
        "findings": [
            {
                "leg": f.leg.value,
                "stage": f.stage.value,
                "kind": f.kind.value,
                "subjects": list(f.subjects),
                "detail": dict(f.detail),
            }
            for f in evidence.findings
        ],
        "rejections": [
            {
                "subject": r.subject,
                "candidate": r.candidate,
                "stage": r.stage.value,
                "reason": r.reason.value,
            }
            for r in evidence.rejections
        ],
        "deltas": [{"name": d.name, "amount_minor": d.amount_minor} for d in evidence.deltas],
        "matched_groups": [g.fingerprint for g in evidence.matched],
        "related": [r.natural_key for r in evidence.related],
        "statement_end": None
        if evidence.statement_end is None
        else format_date(evidence.statement_end),
        "rule_values": {
            "rule_set_id": values.rule_set_id,
            "rule_version": values.rule_version,
            "config_hash": values.config_hash,
            "values": dict(values.values),
        },
    }
