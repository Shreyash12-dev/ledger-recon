"""The matching cascade: each leg runs its stages in a fixed order (FR-11).

Each stage sees only what the stages before it left, so a cheap, certain match
is never taken away by a looser one. Records an identifier tied to a refused
counterpart travel down the cascade as ``linked`` and are left for the break
phase. The result is a pure function of the records and the rules: input order
does not matter, and the same input gives the same groups and fingerprints.

After the two pair legs, the grouping stage explains each payout on a third
leg, ``gateway_payout``: which transactions it settled. The payout-to-bank leg
also gets a grouping stage, for a payout credited by several bank lines.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from recon.engine.legs import LEDGER_GATEWAY, PAYOUT_BANK, Keyed, LegSpec
from recon.engine.model import Evidence, Group, Leg
from recon.engine.model import Stage as StageName
from recon.engine.records import AnyRecord, BankRecord, PayoutRecord, Records
from recon.engine.stage_exact import StageResult, match_exact
from recon.engine.stage_grouping import (
    DEFAULT_LIMITS,
    SearchLimits,
    match_grouping,
    match_split_credits,
)
from recon.engine.stage_tolerance import match_tolerance
from recon.rules.schema import RuleSet

type Stage[L: Keyed, R: Keyed] = Callable[
    [LegSpec[L, R], Iterable[L], Iterable[R], RuleSet, frozenset[str]], StageResult[L, R]
]


# Every stage the cascade runs, in the order it runs them.
CASCADE_STAGES: tuple[tuple[Leg, StageName], ...] = (
    (Leg.LEDGER_GATEWAY, StageName.EXACT),
    (Leg.LEDGER_GATEWAY, StageName.TOLERANCE),
    (Leg.PAYOUT_BANK, StageName.EXACT),
    (Leg.PAYOUT_BANK, StageName.TOLERANCE),
    (Leg.PAYOUT_BANK, StageName.GROUPING),
    (Leg.GATEWAY_PAYOUT, StageName.GROUPING),
)


@dataclass(frozen=True)
class CascadeResult:
    groups: tuple[Group, ...]  # by leg, then stage, then the order each stage found them
    evidence: tuple[Evidence, ...]
    unmatched: frozenset[str]  # natural keys no group on any leg took


def _run_leg[L: Keyed, R: Keyed](
    leg: LegSpec[L, R],
    lefts: Iterable[L],
    rights: Iterable[R],
    rules: RuleSet,
    stages: tuple[Stage[L, R], ...],
) -> tuple[list[Group], list[Evidence]]:
    groups: list[Group] = []
    evidence: list[Evidence] = []
    linked: frozenset[str] = frozenset()
    for stage in stages:
        result = stage(leg, lefts, rights, rules, linked)
        groups.extend(result.groups)
        evidence.extend(result.evidence)
        lefts, rights, linked = result.left_rest, result.right_rest, result.linked
    return groups, evidence


def run_cascade(
    records: Records, rules: RuleSet, limits: SearchLimits = DEFAULT_LIMITS
) -> CascadeResult:
    bank_stages: tuple[Stage[PayoutRecord, BankRecord], ...] = (
        match_exact,
        match_tolerance,
        match_split_credits,
    )
    ledger_groups, ledger_evidence = _run_leg(
        LEDGER_GATEWAY, records.ledger, records.gateway, rules, (match_exact, match_tolerance)
    )
    bank_groups, bank_evidence = _run_leg(
        PAYOUT_BANK, records.payouts, records.bank, rules, bank_stages
    )
    grouping = match_grouping(records.payouts, records.gateway, rules, limits)
    groups = (*ledger_groups, *bank_groups, *grouping.groups)
    evidence = (*ledger_evidence, *bank_evidence, *grouping.evidence)
    taken = {m.natural_key for g in groups for m in g.members}
    every: tuple[AnyRecord, ...] = (
        *records.ledger,
        *records.gateway,
        *records.payouts,
        *records.bank,
    )
    unmatched = frozenset(r.natural_key for r in every if r.natural_key not in taken)
    return CascadeResult(groups, evidence, unmatched)
