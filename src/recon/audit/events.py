"""Append events to the audit log, inside the transaction that makes the change they record.

``append`` takes the caller's session, not an engine: the event is written in
the same transaction as the state change it describes, so the two commit
together or not at all. A state change without its event is not something a
caller can do by forgetting to commit twice. If the event cannot be written,
the change rolls back with it, and that is the correct outcome.

Appends are serialised by a transaction-scoped advisory lock. Each one reads
the newest event's hash as its predecessor, so two transactions appending at
once would otherwise both chain from the same event and fork the log. The lock
is held until commit or rollback, so the next writer always sees the event
before it. ``LOCK TABLE`` would do the same job, but it needs the UPDATE or
DELETE privilege that the application role is deliberately denied.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from sqlalchemy import insert, text
from sqlalchemy.orm import Session

from recon.audit.actions import Action, ActorKind
from recon.audit.chain import GENESIS_HASH, ChainedEvent, event_hash, to_json_value
from recon.db.models import AuditEvent, Base

# Keyed on the table's own oid, so the key needs no number of its own.
_LOCK = text(
    "select pg_advisory_xact_lock(cast(cast(cast('audit_event' as regclass) as oid) as bigint))"
)
_HEAD = text("select hash from audit_event order by seq desc limit 1")
_NOW = text("select clock_timestamp()")
_SEQS = text(
    "select nextval(pg_get_serial_sequence('audit_event', 'seq')) from generate_series(1, :n)"
)
_ISOLATION = text("show transaction_isolation")
READ_COMMITTED = "read committed"


class AuditError(RuntimeError):
    """The event could not be appended as asked."""


@dataclass(frozen=True)
class NewEvent:
    """An event to append: everything but the chain's own fields."""

    actor: str
    actor_kind: ActorKind
    action: Action
    subject: str
    run_id: int | None
    payload: Mapping[str, object]


def append(  # noqa: PLR0913, PLR0917 -- the event's fields, as the design names them
    session: Session,
    actor: str,
    actor_kind: ActorKind,
    action: Action,
    subject: str,
    run_id: int | None,
    payload: Mapping[str, object],
) -> ChainedEvent:
    """Append one event in ``session``'s open transaction, and return it as stored."""
    (event,) = append_many(session, [NewEvent(actor, actor_kind, action, subject, run_id, payload)])
    return event


def append_many(session: Session, events: Sequence[NewEvent]) -> list[ChainedEvent]:
    """Append ``events``, in the order given, in ``session``'s open transaction.

    The caller gives the order, and must give it by natural key so that two runs
    over the same inputs log the same sequence. Raises ``AuditError`` outside a
    transaction or under an isolation level that could fork the chain, and
    ``TypeError`` or ``ValueError`` for a payload with no canonical form, in
    which case nothing is written.
    """
    if not events:
        return []
    if not session.in_transaction():
        raise AuditError(
            "an audit event must be appended inside the transaction that makes the change it "
            "records; none is open"
        )
    payloads = []
    for event in events:  # every payload is checked before anything is locked or written
        payload = to_json_value(event.payload)
        if not isinstance(payload, dict):
            raise TypeError(f"an audit payload must be an object, got {type(payload).__name__}")
        payloads.append(payload)

    connection = session.connection()
    isolation = connection.execute(_ISOLATION).scalar_one()
    if isolation != READ_COMMITTED:
        # Under a snapshot taken before the lock, the newest event would be stale.
        raise AuditError(f"audit events need {READ_COMMITTED} isolation, not {isolation}")
    connection.execute(_LOCK)
    prev_hash = connection.execute(_HEAD).scalar_one_or_none() or GENESIS_HASH
    occurred_at = connection.execute(_NOW).scalar_one()
    seqs = sorted(connection.execute(_SEQS, {"n": len(events)}).scalars())

    chained: list[ChainedEvent] = []
    for seq, event, payload in zip(seqs, events, payloads, strict=True):
        draft = ChainedEvent(
            seq=seq,
            occurred_at=occurred_at,
            actor=event.actor,
            actor_kind=ActorKind(event.actor_kind).value,
            action=Action(event.action).value,
            subject=event.subject,
            run_id=event.run_id,
            payload=payload,
            prev_hash=prev_hash,
            hash="",
        )
        stored = replace(draft, hash=event_hash(draft))
        chained.append(stored)
        prev_hash = stored.hash

    connection.execute(
        insert(Base.metadata.tables[AuditEvent.__tablename__]),
        [
            {
                "seq": e.seq,
                "occurred_at": e.occurred_at,
                "actor": e.actor,
                "actor_kind": e.actor_kind,
                "action": e.action,
                "subject": e.subject,
                "run_id": e.run_id,
                "payload": e.payload,
                "prev_hash": e.prev_hash,
                "hash": e.hash,
            }
            for e in chained
        ],
    )
    return chained
