"""What a cascade run amounts to: groups and records per stage, totals, match rates.

Records are counted across all four sources. Match rates follow DESIGN.md's
success criteria and are over ledger rows: by count, and by value per currency
(an FX row is in its card currency, so currencies are never added together).
Value is the absolute amount, so a refund counts as money at stake whatever its
sign.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from recon.engine.cascade import CascadeResult
from recon.engine.model import Leg, Stage
from recon.engine.records import Records
from recon.money import share_bps, total


@dataclass(frozen=True)
class StageCount:
    leg: Leg
    stage: Stage
    groups: int
    records: int  # distinct records with a member in this stage's groups


@dataclass(frozen=True)
class ValueTotal:
    currency: str
    total_minor: int
    matched_minor: int

    @property
    def rate_bps(self) -> int | None:
        return share_bps(self.matched_minor, self.total_minor) if self.total_minor else None


@dataclass(frozen=True)
class MatchSummary:
    stages: tuple[StageCount, ...]  # every leg and stage, in cascade order
    records: int
    records_matched: int
    ledger_rows: int
    ledger_matched: int
    ledger_value: tuple[ValueTotal, ...]  # by currency code

    @property
    def records_unmatched(self) -> int:
        return self.records - self.records_matched

    @property
    def rate_by_count_bps(self) -> int | None:
        return share_bps(self.ledger_matched, self.ledger_rows) if self.ledger_rows else None

    def to_json(self) -> dict[str, Any]:
        return {
            "stages": [
                {
                    "leg": s.leg.value,
                    "stage": s.stage.value,
                    "groups": s.groups,
                    "records": s.records,
                }
                for s in self.stages
            ],
            "records": self.records,
            "records_matched": self.records_matched,
            "ledger_rows": self.ledger_rows,
            "ledger_matched": self.ledger_matched,
            "ledger_value": [
                {
                    "currency": v.currency,
                    "total_minor": v.total_minor,
                    "matched_minor": v.matched_minor,
                }
                for v in self.ledger_value
            ],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> MatchSummary:
        return cls(
            stages=tuple(
                StageCount(Leg(s["leg"]), Stage(s["stage"]), s["groups"], s["records"])
                for s in data["stages"]
            ),
            records=data["records"],
            records_matched=data["records_matched"],
            ledger_rows=data["ledger_rows"],
            ledger_matched=data["ledger_matched"],
            ledger_value=tuple(
                ValueTotal(v["currency"], v["total_minor"], v["matched_minor"])
                for v in data["ledger_value"]
            ),
        )


def summarise(records: Records, result: CascadeResult) -> MatchSummary:
    stages = []
    for leg in Leg:
        for stage in Stage:
            groups = [g for g in result.groups if g.leg is leg and g.stage is stage]
            keys = {m.natural_key for g in groups for m in g.members}
            stages.append(StageCount(leg, stage, len(groups), len(keys)))

    matched = {m.natural_key for g in result.groups for m in g.members}
    every = [r.natural_key for r in records.ledger]
    every += [r.natural_key for r in records.gateway]
    every += [r.natural_key for r in records.payouts]
    every += [r.natural_key for r in records.bank]
    values: dict[str, tuple[list[int], list[int]]] = {}
    for row in records.ledger:
        everything, taken = values.setdefault(row.currency, ([], []))
        everything.append(abs(row.amount_minor))
        if row.natural_key in matched:
            taken.append(abs(row.amount_minor))
    return MatchSummary(
        stages=tuple(stages),
        records=len(every),
        records_matched=sum(key in matched for key in every),
        ledger_rows=len(records.ledger),
        ledger_matched=sum(r.natural_key in matched for r in records.ledger),
        ledger_value=tuple(
            ValueTotal(currency, total(*values[currency][0]), total(*values[currency][1]))
            for currency in sorted(values)
        ),
    )
