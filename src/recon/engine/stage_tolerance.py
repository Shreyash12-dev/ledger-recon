"""Stage 2: match on amount and date within tolerance, when identifiers do not (FR-13).

Only records no identifier ties to a counterpart are considered: an identifier
that joined a pair the exact stage refused marks a break, and matching either
record on amount alone would hide it.

The amount band is the larger of ``amount_date.amount_minor`` and
``amount_date.amount_bps`` of the left record's amount; the date window is
``amount_date.date_days``. A pair is matched only when each is the other's one
surviving candidate. Two or more candidates on either side is ambiguity: the
stage matches none of them and records the candidates as evidence, however
much closer one looks than another. Guessing is what this stage refuses to do.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from recon.engine.blocking import BlockIndex, Position, widths_for
from recon.engine.legs import Keyed, LegSpec
from recon.engine.model import Evidence, EvidenceKind, Group, Leg, Stage
from recon.engine.stage_exact import StageResult, by_key
from recon.money import tolerance_band
from recon.rules.schema import RuleSet


def match_tolerance[L: Keyed, R: Keyed](
    leg: LegSpec[L, R],
    lefts: Iterable[L],
    rights: Iterable[R],
    rules: RuleSet,
    linked: frozenset[str] = frozenset(),
) -> StageResult[L, R]:
    tolerance = rules.tolerances.amount_date
    left = by_key(lefts)
    right = by_key(rights)

    right_positions: list[tuple[Position, R]] = []
    for other in right:
        place = leg.right_position(other, rules)
        if other.natural_key not in linked and place is not None:
            right_positions.append((place, other))
    index = BlockIndex(right_positions, widths_for(rules), key=lambda r: r.natural_key)

    # Every left record's surviving candidates, and every right record's claimants.
    surviving: list[tuple[L, list[R]]] = []
    claimants: dict[str, list[L]] = {}
    for record in left:
        position = leg.left_position(record, rules)
        if record.natural_key in linked or position is None:
            continue
        band = tolerance_band(position.amount_minor, tolerance.amount_minor, tolerance.amount_bps)
        found = [
            candidate
            for candidate in index.candidates(position, band, tolerance.date_days)
            if leg.compatible(record, candidate)
        ]
        if found:
            surviving.append((record, found))
            for candidate in found:
                claimants.setdefault(candidate.natural_key, []).append(record)

    groups: list[Group] = []
    evidence: list[Evidence] = []
    reported: set[str] = set()  # membership only
    matched: set[str] = set()
    for record, found in surviving:
        if len(found) > 1:
            evidence.append(_ambiguous(leg.leg, record, found))
            continue
        (candidate,) = found
        rivals = claimants[candidate.natural_key]
        if len(rivals) > 1:
            if candidate.natural_key not in reported:
                reported.add(candidate.natural_key)
                evidence.append(_ambiguous(leg.leg, candidate, rivals))
            continue
        groups.append(leg.tolerance_group(record, candidate, rules))
        matched.update((record.natural_key, candidate.natural_key))

    return StageResult(
        groups=tuple(groups),
        evidence=tuple(evidence),
        left_rest=tuple(r for r in left if r.natural_key not in matched),
        right_rest=tuple(r for r in right if r.natural_key not in matched),
        linked=linked,
    )


def _ambiguous(leg: Leg, subject: Keyed, candidates: Sequence[Keyed]) -> Evidence:
    return Evidence(
        leg,
        Stage.TOLERANCE,
        EvidenceKind.AMBIGUOUS_CANDIDATES,
        (subject.natural_key,),
        tuple(sorted(c.natural_key for c in candidates)),
        detail={"candidate_count": len(candidates)},
    )
