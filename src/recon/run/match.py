"""Run the matching cascade for one business date and store what it found.

The cascade itself is pure (``recon.engine``); this module loads canonical
records, records the run, and writes groups and members.

Run identity is ``sha256(business_date, sorted file hashes, rule_set_id,
rule_version, config_hash)``. Submitting a key that already completed is a
no-op that names the run. A group's identity is its fingerprint, so a group a
previous run already stored is not stored twice: it stays with the run that
first found it.

Before a run commits, the allocation laws are checked against what it stored
(``recon.run.allocation_check``); a breach rolls the run back and fails it. Its
breaks are detected and recorded in the same transaction (``recon.run.breaks``),
so a run that fails keeps none of them.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import Engine, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from recon.breaks.detect import Break, detect_breaks
from recon.clock import format_date
from recon.db.models import (
    CANONICAL_MODELS,
    Base,
    MatchGroupRow,
    MatchMemberRow,
    ReconRun,
    SourceFile,
)
from recon.db.schema_version import assert_schema_current
from recon.engine.cascade import CascadeResult, run_cascade
from recon.engine.model import Evidence, Group
from recon.engine.records import Records, record_from_fields
from recon.engine.summary import MatchSummary, summarise
from recon.rules.loader import config_hash
from recon.rules.schema import RuleSet
from recon.run.allocation_check import assert_allocations
from recon.run.breaks import BreakSync, record_breaks

# Files a run reads: anything ingested for the date that did not fail outright.
USABLE_FILES = ("parsed", "partial")


class RunInProgressError(RuntimeError):
    """A run with this key is already running."""


class NothingIngestedError(RuntimeError):
    """No usable file was ingested for the business date, so there is nothing to match."""


@dataclass(frozen=True)
class MatchRunResult:
    run_id: int
    created: bool  # False when the same run had already completed
    groups: int
    message: str
    summary: MatchSummary
    breaks: int = 0  # breaks this run's records leave open, whether or not it opened them


def run_key(
    business_date: date, file_hashes: Sequence[str], rule_set_id: str, version: str, digest: str
) -> str:
    document = [format_date(business_date), sorted(file_hashes), rule_set_id, version, digest]
    text = json.dumps(document, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _file_ids(session: Session, business_date: date) -> tuple[list[int], list[str]]:
    rows = session.execute(
        select(SourceFile.id, SourceFile.sha256)
        .where(SourceFile.business_date == business_date)
        .where(SourceFile.status.in_(USABLE_FILES))
        .order_by(SourceFile.id)
    ).all()
    return [r.id for r in rows], [r.sha256 for r in rows]


def _load(session: Session, business_date: date) -> tuple[Records, dict[str, int]]:
    """The date's canonical records, and each one's row id by natural key."""
    file_ids, _ = _file_ids(session, business_date)
    loaded: dict[str, list[Any]] = {}
    ids: dict[str, int] = {}
    for source_type, model in CANONICAL_MODELS.items():
        rows = session.scalars(
            select(model)
            .where(or_(model.first_file_id.in_(file_ids), model.last_file_id.in_(file_ids)))
            .order_by(model.natural_key)
        ).all()
        columns = [column.key for column in model.__table__.columns]
        loaded[source_type] = [
            record_from_fields(source_type, row.natural_key, {c: getattr(row, c) for c in columns})
            for row in rows
        ]
        ids.update((row.natural_key, row.id) for row in rows)
    records = Records(
        ledger=tuple(loaded["ledger"]),
        gateway=tuple(loaded["gateway_txn"]),
        payouts=tuple(loaded["gateway_payout"]),
        bank=tuple(loaded["bank"]),
    )
    return records, ids


def load_records(engine: Engine, business_date: date) -> Records:
    """Every canonical record from the files ingested for ``business_date``."""
    with Session(engine) as session:
        return _load(session, business_date)[0]


def _evidence_json(item: Evidence) -> dict[str, object]:
    return {
        "leg": item.leg.value,
        "stage": item.stage.value,
        "kind": item.kind.value,
        "subjects": list(item.subjects),
        "candidates": list(item.candidates),
        "detail": dict(item.detail),
    }


def _stats(
    result: CascadeResult,
    summary: MatchSummary,
    stored: int,
    detected: Sequence[Break],
    sync: BreakSync,
) -> dict[str, object]:
    return {
        "groups": len(result.groups),
        "groups_stored": stored,
        "summary": summary.to_json(),
        "breaks": {
            "detected": sync.detected,
            "opened": sync.opened,
            "seen": sync.seen,
            "superseded": sync.superseded,
            "by_cause": dict(sorted(Counter(b.cause.value for b in detected).items())),
        },
        # Kept here until the break tables exist (phase 6).
        "evidence": [_evidence_json(e) for e in result.evidence],
    }


def _store(session: Session, run_id: int, groups: Sequence[Group], ids: dict[str, int]) -> int:
    """Insert groups not already stored under their fingerprint, with their members."""
    if not groups:
        return 0
    table = Base.metadata.tables[MatchGroupRow.__tablename__]
    # A Result has keys(), so dict() would read it as a mapping: unpack rows instead.
    rows = (
        session.connection()
        .execute(
            insert(table)
            .on_conflict_do_nothing(index_elements=["fingerprint"])
            .returning(table.c.fingerprint, table.c.id),
            [
                {
                    "fingerprint": g.fingerprint,
                    "run_id": run_id,
                    "leg": g.leg.value,
                    "stage": g.stage.value,
                    "rule_version": g.rule_version,
                    "confidence": g.confidence_permille,
                    "residual_minor": g.residual_minor,
                    "status": g.status,
                }
                for g in groups
            ],
        )
        .tuples()
        .all()
    )
    stored: dict[str, int] = dict(rows)
    members = [
        {
            "group_id": stored[g.fingerprint],
            "record_type": m.record_type.value,
            "record_id": ids[m.natural_key],
            "natural_key": m.natural_key,
            "role": m.role.value,
            "allocated_minor": m.allocated_minor,
        }
        for g in groups
        if g.fingerprint in stored
        for m in g.members
    ]
    if members:
        session.connection().execute(
            insert(Base.metadata.tables[MatchMemberRow.__tablename__]), members
        )
    return len(stored)


def run_matching(engine: Engine, business_date: date, rules: RuleSet) -> MatchRunResult:
    """Match ``business_date`` under ``rules``, which must already be published.

    Raises ``SchemaOutOfDateError`` before touching anything if the database is
    not at the migration head.
    """
    assert_schema_current(engine)
    header = rules.rule_set
    digest = config_hash(rules)
    with Session(engine) as session, session.begin():
        _, hashes = _file_ids(session, business_date)
        if not hashes:
            raise NothingIngestedError(f"nothing ingested for {format_date(business_date)}")
        key = run_key(business_date, hashes, header.id, header.version, digest)
        run = session.scalar(select(ReconRun).where(ReconRun.run_key == key))
        if run is not None and run.status == "complete":
            stats = run.stats or {}
            return MatchRunResult(
                run.id,
                created=False,
                groups=int(stats["groups"]),
                message=f"no-op: run {run.id} already matched these files under these rules",
                summary=MatchSummary.from_json(stats["summary"]),
                breaks=int(stats.get("breaks", {}).get("detected", 0)),  # absent before phase 6
            )
        if run is not None and run.status == "running":
            raise RunInProgressError(f"run {run.id} for these files and rules is still running")
        if run is None:
            run = ReconRun(
                run_key=key,
                business_date=business_date,
                rule_set_id=header.id,
                rule_version=header.version,
                config_hash=digest,
                status="running",
            )
            session.add(run)
        else:  # a failed run holds nothing worth keeping, so it is simply re-run
            session.execute(delete(MatchGroupRow).where(MatchGroupRow.run_id == run.id))
            run.status, run.stats, run.finished_at = "running", None, None
        session.flush()
        run_id = run.id

    try:
        with Session(engine) as session, session.begin():
            records, ids = _load(session, business_date)
            result = run_cascade(records, rules)
            summary = summarise(records, result)
            stored = _store(session, run_id, result.groups, ids)
            # Both allocation laws, asserted before anything commits.
            session.flush()
            assert_allocations(session, [g.fingerprint for g in result.groups], rules)
            detected = detect_breaks(records, result, rules)
            sync = record_breaks(session, run_id, detected)
            session.execute(
                update(ReconRun)
                .where(ReconRun.id == run_id)
                .values(
                    status="complete",
                    stats=_stats(result, summary, stored, detected, sync),
                    finished_at=func.now(),
                )
            )
    except BaseException:
        with Session(engine) as session, session.begin():
            session.execute(
                update(ReconRun)
                .where(ReconRun.id == run_id)
                .values(status="failed", finished_at=func.now())
            )
        raise
    return MatchRunResult(
        run_id,
        created=True,
        groups=len(result.groups),
        message=(
            f"run {run_id}: {len(result.groups)} groups, {len(result.unmatched)} unmatched, "
            f"{sync.detected} breaks ({sync.opened} opened)"
        ),
        summary=summary,
        breaks=sync.detected,
    )
