"""The matching cascade: each leg runs its stages in a fixed order (FR-11).

Each stage sees only what the stages before it left, so a cheap, certain match
is never taken away by a looser one. Records an identifier tied to a refused
counterpart travel down the cascade as ``linked`` and are left for the break
phase. The result is a pure function of the records and the rules: input order
does not matter, and the same input gives the same groups and fingerprints.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from recon.engine.legs import LEDGER_GATEWAY, PAYOUT_BANK, Keyed, LegSpec
from recon.engine.model import Evidence, Group
from recon.engine.records import Records
from recon.engine.stage_exact import StageResult, match_exact
from recon.engine.stage_tolerance import match_tolerance
from recon.rules.schema import RuleSet

type Stage[L: Keyed, R: Keyed] = Callable[
    [LegSpec[L, R], Iterable[L], Iterable[R], RuleSet, frozenset[str]], StageResult[L, R]
]


@dataclass(frozen=True)
class CascadeResult:
    groups: tuple[Group, ...]  # by leg, then stage, then the order each stage found them
    evidence: tuple[Evidence, ...]
    unmatched: frozenset[str]  # natural keys no group took


def _run_leg[L: Keyed, R: Keyed](
    leg: LegSpec[L, R], lefts: Iterable[L], rights: Iterable[R], rules: RuleSet
) -> tuple[list[Group], list[Evidence], set[str]]:
    stages: tuple[Stage[L, R], ...] = (match_exact, match_tolerance)
    groups: list[Group] = []
    evidence: list[Evidence] = []
    linked: frozenset[str] = frozenset()
    for stage in stages:
        result = stage(leg, lefts, rights, rules, linked)
        groups.extend(result.groups)
        evidence.extend(result.evidence)
        lefts, rights, linked = result.left_rest, result.right_rest, result.linked
    rest = {r.natural_key for r in lefts} | {r.natural_key for r in rights}
    return groups, evidence, rest


def run_cascade(records: Records, rules: RuleSet) -> CascadeResult:
    groups: list[Group] = []
    evidence: list[Evidence] = []
    unmatched: set[str] = set()
    for leg_groups, leg_evidence, leg_rest in (
        _run_leg(LEDGER_GATEWAY, records.ledger, records.gateway, rules),
        _run_leg(PAYOUT_BANK, records.payouts, records.bank, rules),
    ):
        groups.extend(leg_groups)
        evidence.extend(leg_evidence)
        unmatched |= leg_rest
    return CascadeResult(tuple(groups), tuple(evidence), frozenset(unmatched))
