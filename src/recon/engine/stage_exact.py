"""Stage 1: match where an identifier exists on both sides (FR-12).

An identifier is only trusted when it joins exactly one record to exactly one
record. One id on two ledger rows (a duplicate webhook) or on two bank lines is
ambiguity, and nothing is matched. A pair the identifier joins must also agree
on amount within ``tolerances.exact_id``; the leg decides what agreeing means.

Every record an identifier joined but this stage refused is returned in
``linked``. Those are breaks, not pairs for a later stage to rescue on amount.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from recon.engine.legs import Keyed, LegSpec
from recon.engine.model import Evidence, EvidenceKind, Group, Stage
from recon.rules.schema import RuleSet


@dataclass(frozen=True)
class StageResult[L: Keyed, R: Keyed]:
    groups: tuple[Group, ...]
    evidence: tuple[Evidence, ...]
    left_rest: tuple[L, ...]  # what no group took, in natural-key order
    right_rest: tuple[R, ...]
    linked: frozenset[str] = frozenset()  # tied to a counterpart by identifier


def by_key[T: Keyed](records: Iterable[T]) -> list[T]:
    return sorted(records, key=lambda record: record.natural_key)


def _index[T: Keyed](records: list[T], ref_of: Callable[[T], str | None]) -> dict[str, list[T]]:
    index: dict[str, list[T]] = {}
    for record in records:  # already in natural-key order, so each list is too
        ref = ref_of(record)
        if ref:
            index.setdefault(ref, []).append(record)
    return index


def match_exact[L: Keyed, R: Keyed](
    leg: LegSpec[L, R],
    lefts: Iterable[L],
    rights: Iterable[R],
    rules: RuleSet,
    linked: frozenset[str] = frozenset(),
) -> StageResult[L, R]:
    """Match identifier-joined pairs that agree; explain every joined pair that does not.

    Records already in ``linked`` are left alone.
    """
    left = [r for r in by_key(lefts) if r.natural_key not in linked]
    right = [r for r in by_key(rights) if r.natural_key not in linked]
    left_by_ref = _index(left, leg.left_ref)
    right_by_ref = _index(right, leg.right_ref)

    groups: list[Group] = []
    evidence: list[Evidence] = []
    joined: set[str] = set()
    matched: set[str] = set()
    for ref in sorted(left_by_ref.keys() & right_by_ref.keys()):
        lefts_here, rights_here = left_by_ref[ref], right_by_ref[ref]
        keys = sorted(r.natural_key for r in (*lefts_here, *rights_here))
        joined.update(keys)
        if len(lefts_here) != 1 or len(rights_here) != 1:
            evidence.append(
                Evidence(
                    leg.leg,
                    Stage.EXACT,
                    EvidenceKind.AMBIGUOUS_IDENTIFIER,
                    tuple(keys),
                    detail={"identifier": ref},
                )
            )
            continue
        outcome = leg.exact(lefts_here[0], rights_here[0], rules)
        if isinstance(outcome, Group):
            groups.append(outcome)
            matched.update(keys)
        else:
            evidence.append(outcome)

    return StageResult(
        groups=tuple(groups),
        evidence=tuple(evidence),
        left_rest=tuple(r for r in by_key(lefts) if r.natural_key not in matched),
        right_rest=tuple(r for r in by_key(rights) if r.natural_key not in matched),
        linked=linked | frozenset(joined - matched),
    )
