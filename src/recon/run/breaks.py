"""Store a run's breaks, and move them along the state machine.

A run recomputes every break and diffs it against what is stored, with four
outcomes and nothing else (DESIGN.md, re-run semantics):

1. a break the stored state does not have is opened;
2. a break that is still there is *seen again*: its run, amount and severity are
   updated and new evidence is appended, but its state is not touched;
3. a break whose subject comes back after it was resolved is not reopened: a new
   break is opened with ``supersedes`` pointing at the resolved one;
4. a resolved break is left completely alone.

A break's identity is its fingerprint, over cause and subjects. At most one *live*
break holds a fingerprint (a partial unique index), so two runs racing to open the
same break cannot both succeed.

Breaks that a run no longer finds are not closed here. A run sees one business
date's files, so it cannot tell a break that was fixed from one that belongs to
another date's files; closing them (``AUTO_RESOLVED``) is for the policy phase.

Every change here appends its audit event in the caller's transaction:
``break_opened`` for a new break, ``break_evidence_added`` for each evidence
row actually stored (with the break's amount and severity as this run left
them, and a digest of the evidence itself), and ``break_resolved`` or
``break_transitioned`` for a move.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from recon.audit.actions import ENGINE_ACTOR, Action, ActorKind, break_subject
from recon.audit.chain import digest
from recon.audit.events import NewEvent, append, append_many
from recon.breaks.classify import classification_payload
from recon.breaks.detect import Break
from recon.breaks.evidence import evidence_payload
from recon.breaks.lifecycle import RESOLVED, BreakState, is_resolved, transition
from recon.db.models import Base, BreakEvidenceRow, BreakItem

CLASSIFIED_BY_RULES = "rules"
RESOLVED_VALUES = sorted(state.value for state in RESOLVED)


@dataclass(frozen=True)
class BreakSync:
    """What recording a run's breaks did."""

    detected: int
    opened: int  # new rows, including those that supersede a resolved break
    seen: int  # live breaks found again
    superseded: int  # of ``opened``, the ones replacing a resolved break


def _live(session: Session, fingerprints: Sequence[str]) -> dict[str, BreakItem]:
    rows = session.scalars(
        select(BreakItem)
        .where(BreakItem.fingerprint.in_(fingerprints))
        .where(BreakItem.state.not_in(RESOLVED_VALUES))
    )
    return {row.fingerprint: row for row in rows}


def _latest_resolved(session: Session, fingerprints: Sequence[str]) -> dict[str, int]:
    """The id of the most recent resolved break under each fingerprint."""
    if not fingerprints:
        return {}
    rows = session.execute(
        select(BreakItem.fingerprint, func.max(BreakItem.id))
        .where(BreakItem.fingerprint.in_(fingerprints))
        .where(BreakItem.state.in_(RESOLVED_VALUES))
        .group_by(BreakItem.fingerprint)
    ).tuples()
    return dict(rows.all())


def record_breaks(session: Session, run_id: int, detected: Sequence[Break]) -> BreakSync:
    """Open, update and supersede breaks for ``run_id``; append this run's evidence to all."""
    if not detected:
        return BreakSync(0, 0, 0, 0)
    live = _live(session, [b.fingerprint for b in detected])
    for found in detected:
        row = live.get(found.fingerprint)
        if row is not None:  # seen again: bookkeeping only, never the state
            row.last_seen_run_id = run_id
            row.amount_minor = found.amount_minor
            row.currency = found.currency
            row.severity = found.severity.value
    session.flush()

    new = [b for b in detected if b.fingerprint not in live]
    resolved = _latest_resolved(session, [b.fingerprint for b in new])
    break_ids = {fp: row.id for fp, row in live.items()}
    if new:
        table = Base.metadata.tables[BreakItem.__tablename__]
        inserted = (
            session.connection()
            .execute(
                insert(table).returning(table.c.fingerprint, table.c.id),
                [
                    {
                        "fingerprint": b.fingerprint,
                        "cause": b.cause.value,
                        "classified_by": CLASSIFIED_BY_RULES,
                        "severity": b.severity.value,
                        "amount_minor": b.amount_minor,
                        "currency": b.currency,
                        "state": BreakState.OPEN.value,
                        "opened_run_id": run_id,
                        "last_seen_run_id": run_id,
                        "supersedes": resolved.get(b.fingerprint),
                    }
                    for b in new
                ],
            )
            .tuples()
            .all()
        )
        break_ids.update(dict(inserted))

    bodies = {
        (b.fingerprint, kind): body
        for b in detected
        for kind, body in (
            ("evidence", evidence_payload(b.evidence)),
            ("classification", classification_payload(b.classification)),
        )
    }
    evidence = Base.metadata.tables[BreakEvidenceRow.__tablename__]
    stored = (
        session.connection()
        .execute(
            insert(evidence)
            .on_conflict_do_nothing(index_elements=["break_id", "run_id", "kind"])
            .returning(evidence.c.break_id, evidence.c.kind, evidence.c.id),
            [
                {"break_id": break_ids[fp], "run_id": run_id, "kind": kind, "payload": body}
                for (fp, kind), body in bodies.items()
            ],
        )
        .tuples()
        .all()
    )
    evidence_ids = {(break_id, kind): row_id for break_id, kind, row_id in stored}

    events = [
        NewEvent(
            ENGINE_ACTOR,
            ActorKind.ENGINE,
            Action.BREAK_OPENED,
            break_subject(b.fingerprint),
            run_id,
            {
                "break_id": break_ids[b.fingerprint],
                "fingerprint": b.fingerprint,
                "cause": b.cause.value,
                "classified_by": CLASSIFIED_BY_RULES,
                "severity": b.severity.value,
                "amount_minor": b.amount_minor,
                "currency": b.currency,
                "supersedes": resolved.get(b.fingerprint),
            },
        )
        for b in sorted(new, key=lambda item: item.fingerprint)
    ]
    by_fingerprint = {b.fingerprint: b for b in detected}
    for fp, kind in sorted(bodies):
        evidence_id = evidence_ids.get((break_ids[fp], kind))
        if evidence_id is None:  # already stored for this run: nothing changed
            continue
        found = by_fingerprint[fp]
        events.append(
            NewEvent(
                ENGINE_ACTOR,
                ActorKind.ENGINE,
                Action.BREAK_EVIDENCE_ADDED,
                break_subject(fp),
                run_id,
                {
                    "break_id": break_ids[fp],
                    "evidence_id": evidence_id,
                    "kind": kind,
                    "evidence_sha256": digest(bodies[fp, kind]),
                    # As this run leaves the break: a break seen again may have moved.
                    "amount_minor": found.amount_minor,
                    "currency": found.currency,
                    "severity": found.severity.value,
                },
            )
        )
    append_many(session, events)
    return BreakSync(
        detected=len(detected),
        opened=len(new),
        seen=len(live),
        superseded=sum(1 for b in new if b.fingerprint in resolved),
    )


def move_break(  # noqa: PLR0913 -- who moved it is part of the move
    session: Session,
    break_id: int,
    target: BreakState,
    *,
    actor: str,
    actor_kind: ActorKind,
    run_id: int | None = None,
) -> BreakState:
    """Move a break to ``target`` if the transition table allows it; otherwise raise.

    The row is locked while its state is read, so two moves cannot both start from
    the same state. A break that becomes resolved is timestamped, and from then on
    no move leaves that state. Raises ``LookupError`` for an id that does not exist
    and ``IllegalTransitionError`` for a move outside the table, changing nothing.

    The move is recorded as ``break_resolved`` or ``break_transitioned``, by
    ``actor``, in the same transaction. There is no default actor, so a move
    cannot be recorded as the engine's by omission.
    """
    row = session.execute(
        select(BreakItem.state, BreakItem.fingerprint)
        .where(BreakItem.id == break_id)
        .with_for_update()
    ).first()
    if row is None:
        raise LookupError(f"no break {break_id}")
    current = BreakState(row.state)
    new = transition(current, target)
    session.execute(
        update(BreakItem)
        .where(BreakItem.id == break_id)
        .values(state=new.value, resolved_at=func.now() if is_resolved(new) else None)
    )
    append(
        session,
        actor,
        actor_kind,
        Action.BREAK_RESOLVED if is_resolved(new) else Action.BREAK_TRANSITIONED,
        break_subject(row.fingerprint),
        run_id,
        {"break_id": break_id, "from_state": current.value, "to_state": new.value},
    )
    return new
