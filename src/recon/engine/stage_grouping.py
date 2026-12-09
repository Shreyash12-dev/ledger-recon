"""Stage 3: N-to-M grouping, the stage where naive implementations die (FR-14).

Gateway transactions are grouped into the payout that settled them, on the
``gateway_payout`` leg, by three paths tried in order:

1. **Declared.** A transaction carrying a payout reference belongs to that
   payout. One linear pass; it handles the overwhelming majority of payouts.
   The payout net less its members' nets is the payout's *gap*.
2. **Reconstructed, bounded.** A payout no transaction names is rebuilt from
   the unsettled transactions in its currency and settlement window, by a
   subset-sum search that is capped three ways (candidates, states, steps) and
   allowed to fail. Several fitting subsets is ambiguity, and none is chosen.
3. **Split.** A transaction no payout names, such as a refund deducted across
   two payouts, is allocated greedily in natural-key order to the gaps the
   declared payouts left, each allocation its own member row. This only runs
   when, in a pool of one currency, settlement day and sign, the unassigned
   amounts and the gaps agree within tolerance: otherwise a refund could be
   used to paper over a gap with some other cause.

A declared payout is matched when its residual after splits is within the
grouping tolerance, and is otherwise evidence. On the ``payout_bank`` leg,
:func:`match_split_credits` applies path 3 to a payout credited by several
bank lines that share its reference.

Everything is iterated in natural-key order, so the same input in any order
gives the same groups.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum

from recon.clock import local_date
from recon.engine.allocation import Slot, allocate_greedy, grouping_tolerance
from recon.engine.legs import LegSpec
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
from recon.engine.records import BankRecord, GatewayRecord, PayoutRecord
from recon.engine.stage_exact import StageResult, by_key
from recon.money import net_of, total, within
from recon.rules.schema import RuleSet
from recon.rules.settlement import credit_date

# --- bounded subset search ------------------------------------------------------------


@dataclass(frozen=True)
class SearchLimits:
    """How much work reconstruction may do before it gives up.

    These bound the engine's running time, not what counts as a match, so they
    are not rules: no tolerance or window lives here.
    """

    max_states: int  # distinct partial sums held at once
    max_steps: int  # partial sums examined in all


DEFAULT_LIMITS = SearchLimits(max_states=50_000, max_steps=1_000_000)


class SearchOutcome(StrEnum):
    FOUND = "found"
    NO_SUBSET = "no_subset"
    AMBIGUOUS = "ambiguous"
    TOO_MANY_CANDIDATES = "too_many_candidates"
    SEARCH_CAPPED = "search_capped"


@dataclass(frozen=True)
class SubsetSearch:
    outcome: SearchOutcome
    chosen: tuple[int, ...]  # indices into the amounts, ascending; empty unless FOUND
    candidate_count: int


# A path back through the search: (index taken, the path before it).
type _Path = tuple[int, _Path] | None


def _bounds(amounts: Sequence[int]) -> tuple[list[int], list[int]]:
    """The least and greatest sum each suffix of ``amounts`` can add."""
    lowest, highest = [0], [0]
    for amount in reversed(amounts):
        lowest.append(total(lowest[-1], min(amount, 0)))
        highest.append(total(highest[-1], max(amount, 0)))
    return lowest[::-1], highest[::-1]


def _arrive(states: dict[int, tuple[int, _Path]], partial: int, ways: int, path: _Path) -> None:
    """Add ``ways`` subsets reaching ``partial``, counting to two and keeping one path."""
    before, kept = states.get(partial, (0, None))
    combined = min(total(before, ways), 2)
    states[partial] = (combined, path if combined == 1 and not before else kept)


def find_subset(
    amounts: Sequence[int],
    target_minor: int,
    tolerance_minor: int,
    *,
    max_candidates: int,
    limits: SearchLimits = DEFAULT_LIMITS,
) -> SubsetSearch:
    """The one non-empty subset of ``amounts`` whose sum is within tolerance of the target.

    A dynamic program over partial sums in minor units, which counts the
    subsets reaching each sum (up to two, which is all ambiguity needs) and
    keeps one path back. A partial sum that the remaining amounts can no longer
    bring within reach of the target is dropped. The search refuses outright
    above ``max_candidates``, and stops when it would hold more than
    ``limits.max_states`` sums or examine more than ``limits.max_steps``.
    """
    count = len(amounts)
    if count > max_candidates:
        return SubsetSearch(SearchOutcome.TOO_MANY_CANDIDATES, (), count)
    low, high = net_of(target_minor, tolerance_minor), total(target_minor, tolerance_minor)
    if within(target_minor, 0, tolerance_minor):  # nothing at all would fit: no evidence in that
        return SubsetSearch(SearchOutcome.NO_SUBSET, (), count)
    lowest, highest = _bounds(amounts)

    def reachable(partial: int, rest: int) -> bool:
        return total(partial, lowest[rest]) <= high and total(partial, highest[rest]) >= low

    states: dict[int, tuple[int, _Path]] = {0: (1, None)} if reachable(0, 0) else {}
    steps = 0
    for index, amount in enumerate(amounts):
        following: dict[int, tuple[int, _Path]] = {}
        for partial, (ways, path) in states.items():
            steps += 1
            if reachable(partial, index + 1):
                _arrive(following, partial, ways, path)
            taken = total(partial, amount)
            if reachable(taken, index + 1):
                _arrive(following, taken, ways, (index, path))
        if len(following) > limits.max_states or steps > limits.max_steps:
            return SubsetSearch(SearchOutcome.SEARCH_CAPPED, (), count)
        states = following
        if not states:
            break

    # Every surviving sum is within tolerance of the target: nothing remains to add.
    ways = min(total(*(w for w, _ in states.values())), 2)
    if ways == 0:
        return SubsetSearch(SearchOutcome.NO_SUBSET, (), count)
    if ways > 1:
        return SubsetSearch(SearchOutcome.AMBIGUOUS, (), count)
    ((_, path),) = states.values()
    chosen: list[int] = []
    while path is not None:
        chosen.append(path[0])
        path = path[1]
    return SubsetSearch(SearchOutcome.FOUND, tuple(sorted(chosen)), count)


# --- path 1 to 3: gateway transactions into payouts ----------------------------------------


def payout_day(payout: PayoutRecord, rules: RuleSet) -> date:
    """The day a payout is credited: as reported, or the local day it was initiated."""
    return payout.expected_credit_date or local_date(payout.initiated_at, rules.settlement.timezone)


@dataclass
class _Declared:
    payout: PayoutRecord
    members: list[GatewayRecord]
    gap_minor: int  # payout net less the members' nets
    splits: list[tuple[str, int]] = field(default_factory=list)  # (whole's key, allocated)


def _evidence(
    kind: EvidenceKind,
    subjects: Iterable[str],
    candidates: Iterable[str] = (),
    **detail: int | str,
) -> Evidence:
    return Evidence(
        Leg.GATEWAY_PAYOUT,
        Stage.GROUPING,
        kind,
        tuple(sorted(subjects)),
        tuple(sorted(candidates)),
        detail=dict(sorted(detail.items())),
    )


def _payout_group(
    payout: PayoutRecord,
    parts: Sequence[tuple[str, int]],
    residual: int,
    confidence: int,
    rules: RuleSet,
) -> Group:
    members = [Member(RecordType.PAYOUT, payout.natural_key, Role.PRINCIPAL, payout.net_minor)]
    members += [
        Member(RecordType.GATEWAY_TXN, key, Role.PRINCIPAL, amount) for key, amount in parts
    ]
    return make_group(
        Leg.GATEWAY_PAYOUT,
        Stage.GROUPING,
        rules,
        members,
        residual_minor=residual,
        confidence_permille=confidence,
    )


class _Grouper:
    """One run of the grouping stage; the paths share what is still unassigned."""

    def __init__(
        self,
        payouts: Iterable[PayoutRecord],
        txns: Iterable[GatewayRecord],
        rules: RuleSet,
        limits: SearchLimits,
    ) -> None:
        self.rules = rules
        self.limits = limits
        self.payouts = by_key(payouts)
        self.txns = by_key(txns)
        self.groups: list[Group] = []
        self.evidence: list[Evidence] = []
        self.declared: list[_Declared] = []
        # Transactions that name no payout, by key, until a path takes them.
        self.free: dict[str, GatewayRecord] = {t.natural_key: t for t in self.txns
                                               if not t.payout_ref}  # fmt: skip
        self._days: dict[str, date] = {}

    def day_of(self, txn: GatewayRecord) -> date:
        if txn.natural_key not in self._days:
            self._days[txn.natural_key] = credit_date(txn.captured_at, self.rules)
        return self._days[txn.natural_key]

    def in_window(self, txn: GatewayRecord, currency: str, day: date) -> bool:
        return txn.settle_currency == currency and self.day_of(txn) == day

    # path 1
    def declare(self) -> list[PayoutRecord]:
        """Group by payout reference; return the payouts nothing names."""
        named: dict[str, list[GatewayRecord]] = {}
        for txn in self.txns:
            if txn.payout_ref:
                named.setdefault(txn.payout_ref, []).append(txn)
        refs = {p.payout_ref for p in self.payouts}
        for ref in sorted(named.keys() - refs):
            self.evidence.append(_evidence(EvidenceKind.UNKNOWN_PAYOUT,
                                           (t.natural_key for t in named[ref]),
                                           identifier=ref))  # fmt: skip
        unnamed = []
        for payout in self.payouts:
            members = named.get(payout.payout_ref, [])
            if not members:
                unnamed.append(payout)
                continue
            foreign = [m for m in members if m.settle_currency != payout.currency]
            if foreign:
                self.evidence.append(
                    _evidence(
                        EvidenceKind.MISMATCHED_RECORDS,
                        [payout.natural_key, *(m.natural_key for m in foreign)],
                        payout_currency=payout.currency,
                    )
                )
                continue
            gap = net_of(payout.net_minor, *(m.net_minor for m in members))
            self.declared.append(_Declared(payout, members, gap))
        return unnamed

    # path 2
    def reconstruct(self, payouts: Sequence[PayoutRecord]) -> None:
        """Rebuild each unnamed payout from the unassigned transactions in its window.

        Every payout searches the same pool, so a subset is only taken when it is
        the one subset that fits and no other payout's subset shares a member.
        """
        grouping = self.rules.tolerances.grouping
        window = grouping.residual_minor_total
        found: dict[str, tuple[PayoutRecord, list[GatewayRecord]]] = {}
        for payout in payouts:
            day = payout_day(payout, self.rules)
            pool = [t for t in self.free.values() if self.in_window(t, payout.currency, day)]
            search = find_subset(
                [t.net_minor for t in pool],
                payout.net_minor,
                window,
                max_candidates=grouping.max_members,
                limits=self.limits,
            )
            if search.outcome is SearchOutcome.FOUND:
                found[payout.natural_key] = (payout, [pool[i] for i in search.chosen])
                continue
            kind = (
                EvidenceKind.GROUPING_AMBIGUOUS
                if search.outcome is SearchOutcome.AMBIGUOUS
                else EvidenceKind.GROUPING_UNDETERMINED
            )
            listed = search.outcome is not SearchOutcome.TOO_MANY_CANDIDATES
            self.evidence.append(
                _evidence(
                    kind,
                    [payout.natural_key],
                    (t.natural_key for t in pool) if listed else (),
                    reason=search.outcome.value,
                    candidate_count=search.candidate_count,
                    target_minor=payout.net_minor,
                    tolerance_minor=window,
                )
            )

        claims: dict[str, int] = {}
        for _, chosen in found.values():
            for txn in chosen:
                claims[txn.natural_key] = claims.get(txn.natural_key, 0) + 1
        for key in sorted(found):
            payout, chosen = found[key]
            if any(claims[t.natural_key] > 1 for t in chosen):
                self.evidence.append(
                    _evidence(
                        EvidenceKind.GROUPING_AMBIGUOUS,
                        [key],
                        (t.natural_key for t in chosen),
                        reason="overlapping",
                        candidate_count=len(chosen),
                        target_minor=payout.net_minor,
                        tolerance_minor=window,
                    )
                )
                continue
            residual = net_of(payout.net_minor, *(t.net_minor for t in chosen))
            tolerance = grouping_tolerance(self.rules, len(chosen))
            if not within(residual, 0, tolerance):
                self.evidence.append(self._residual(payout, residual, tolerance, len(chosen)))
                continue
            parts = [(t.natural_key, t.net_minor) for t in chosen]
            self.groups.append(
                _payout_group(payout, parts, residual, Confidence.RECONSTRUCTED, self.rules)
            )
            for txn in chosen:
                del self.free[txn.natural_key]

    # path 3
    def split(self) -> None:
        """Allocate unassigned transactions to declared payouts' gaps, pool by pool."""
        gapped: dict[tuple[str, date, bool], list[_Declared]] = {}
        for entry in self.declared:
            tolerance = grouping_tolerance(self.rules, len(entry.members))
            if not within(entry.gap_minor, 0, tolerance):
                pool = (entry.payout.currency, payout_day(entry.payout, self.rules),
                        entry.gap_minor < 0)  # fmt: skip
                gapped.setdefault(pool, []).append(entry)
        for (currency, day, negative), entries in sorted(gapped.items()):
            wholes = [
                t
                for t in self.free.values()
                if t.net_minor
                and (t.net_minor < 0) == negative
                and self.in_window(t, currency, day)
            ]
            if wholes:
                self._split_pool(wholes, entries)

    def _split_pool(self, wholes: list[GatewayRecord], entries: list[_Declared]) -> None:
        grouping = self.rules.tolerances.grouping
        unassigned = total(*(t.net_minor for t in wholes))
        gaps = total(*(e.gap_minor for e in entries))
        payouts = [e.payout.natural_key for e in entries]
        if not within(unassigned, gaps, grouping.residual_minor_total):
            self.evidence.append(
                _evidence(EvidenceKind.SPLIT_UNBALANCED, (t.natural_key for t in wholes), payouts,
                          unassigned_minor=unassigned, gap_minor=gaps)
            )  # fmt: skip
            return
        room = {e.payout.natural_key: e.gap_minor for e in entries}
        by_payout = {e.payout.natural_key: e for e in entries}
        for whole in wholes:  # in natural-key order: free was built from sorted input
            placed = allocate_greedy(
                whole.net_minor,
                [Slot(key, gap) for key, gap in room.items()],
                grouping_tolerance(self.rules, 1),
            )
            for key, amount in placed.allocations:
                room[key] = net_of(room[key], amount)
                by_payout[key].splits.append((whole.natural_key, amount))
        if len(wholes) > 1:
            self.evidence.append(
                _evidence(EvidenceKind.SPLIT_BY_ORDER, (t.natural_key for t in wholes), payouts,
                          whole_count=len(wholes), payout_count=len(entries))
            )  # fmt: skip

    def settle_declared(self) -> None:
        """Match each declared payout whose residual, after splits, is within tolerance."""
        for entry in self.declared:
            parts = [(m.natural_key, m.net_minor) for m in entry.members] + entry.splits
            residual = net_of(entry.gap_minor, *(amount for _, amount in entry.splits))
            tolerance = grouping_tolerance(self.rules, len(parts))
            if not within(residual, 0, tolerance):
                self.evidence.append(
                    self._residual(entry.payout, residual, tolerance, len(entry.members))
                )
                continue
            confidence = Confidence.SPLIT if entry.splits else Confidence.DECLARED
            self.groups.append(_payout_group(entry.payout, parts, residual, confidence,
                                             self.rules))  # fmt: skip

    @staticmethod
    def _residual(payout: PayoutRecord, residual: int, tolerance: int, members: int) -> Evidence:
        return _evidence(
            EvidenceKind.GROUPING_RESIDUAL,
            [payout.natural_key],
            residual_minor=residual,
            tolerance_minor=tolerance,
            member_count=members,
            payout_net_minor=payout.net_minor,
        )

    def result(self) -> StageResult[PayoutRecord, GatewayRecord]:
        taken = {m.natural_key for g in self.groups for m in g.members}
        return StageResult(
            groups=tuple(sorted(self.groups, key=_payout_of)),
            evidence=tuple(sorted(self.evidence, key=lambda e: (e.subjects, e.kind.value))),
            left_rest=tuple(p for p in self.payouts if p.natural_key not in taken),
            right_rest=tuple(t for t in self.txns if t.natural_key not in taken),
        )


def _payout_of(group: Group) -> str:
    return next(m.natural_key for m in group.members if m.record_type is RecordType.PAYOUT)


def match_grouping(
    payouts: Iterable[PayoutRecord],
    txns: Iterable[GatewayRecord],
    rules: RuleSet,
    limits: SearchLimits = DEFAULT_LIMITS,
) -> StageResult[PayoutRecord, GatewayRecord]:
    """Group gateway transactions into payouts: declared, then reconstructed, then split."""
    grouper = _Grouper(payouts, txns, rules, limits)
    unnamed = grouper.declare()
    grouper.reconstruct(unnamed)
    grouper.split()
    grouper.settle_declared()
    return grouper.result()


# --- path 3 on the bank leg: one payout, several credits ------------------------------------


def match_split_credits(
    leg: LegSpec[PayoutRecord, BankRecord],
    lefts: Iterable[PayoutRecord],
    rights: Iterable[BankRecord],
    rules: RuleSet,
    linked: frozenset[str] = frozenset(),
) -> StageResult[PayoutRecord, BankRecord]:
    """A payout whose reference is on several bank lines, allocated across them by key order.

    Only the case the exact stage refused for ambiguity is taken: one payout,
    two or more bank lines in its currency, all sharing its reference. The
    payout's net is placed greedily; a line left with nothing allocated means
    the lines are not parts of one credit (a duplicated credit, say), and
    nothing is matched.
    """
    left = by_key(lefts)
    right = by_key(rights)
    payouts_by_ref: dict[str, list[PayoutRecord]] = {}
    for payout in left:
        if payout.natural_key in linked and leg.left_ref(payout):
            payouts_by_ref.setdefault(payout.payout_ref, []).append(payout)
    lines_by_ref: dict[str, list[BankRecord]] = {}
    for line in right:
        ref = leg.right_ref(line)
        if line.natural_key in linked and ref:
            lines_by_ref.setdefault(ref, []).append(line)

    groups: list[Group] = []
    matched: set[str] = set()
    for ref in sorted(payouts_by_ref.keys() & lines_by_ref.keys()):
        payouts, lines = payouts_by_ref[ref], lines_by_ref[ref]
        if len(payouts) != 1 or len(lines) < 2:
            continue
        (payout,) = payouts
        if any(line.currency != payout.currency for line in lines):
            continue
        tolerance = grouping_tolerance(rules, len(lines))
        placed = allocate_greedy(
            payout.net_minor,
            [Slot(line.natural_key, line.amount_minor) for line in lines],
            tolerance,
        )
        if len(placed.allocations) != len(lines) or not within(placed.remaining_minor, 0,
                                                                tolerance):  # fmt: skip
            continue
        members = [Member(RecordType.PAYOUT, payout.natural_key, Role.PRINCIPAL, payout.net_minor)]
        members += [Member(RecordType.BANK, key, Role.PRINCIPAL, amount)
                    for key, amount in placed.allocations]  # fmt: skip
        groups.append(
            make_group(
                Leg.PAYOUT_BANK,
                Stage.GROUPING,
                rules,
                members,
                residual_minor=placed.remaining_minor,
                confidence_permille=Confidence.SPLIT,
            )
        )
        matched.add(payout.natural_key)
        matched.update(line.natural_key for line in lines)

    return StageResult(
        groups=tuple(groups),
        evidence=(),
        left_rest=tuple(p for p in left if p.natural_key not in matched),
        right_rest=tuple(b for b in right if b.natural_key not in matched),
        linked=linked - matched,
    )
