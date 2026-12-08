"""Upsert canonical records by natural key: never a second row for one key."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from recon.canonical.normalize import CanonicalRow
from recon.db.models import CanonicalRecord

_LOOKUP_BATCH = 10_000


@dataclass(frozen=True)
class UpsertCounts:
    inserted: int
    updated: int


def upsert(
    session: Session,
    model: type[CanonicalRecord],
    rows: Sequence[CanonicalRow],
    file_id: int,
) -> UpsertCounts:
    """Insert new records and update existing ones, bumping their revision.

    ``rows`` must have distinct natural keys. They are written in natural-key
    order, so the result, surrogate ids included, does not depend on file order.
    """
    if not rows:
        return UpsertCounts(0, 0)
    ordered = sorted(rows, key=lambda row: row.natural_key)
    keys = [row.natural_key for row in ordered]
    existing = 0
    for start in range(0, len(keys), _LOOKUP_BATCH):
        batch = keys[start : start + _LOOKUP_BATCH]
        found = session.scalars(select(model.natural_key).where(model.natural_key.in_(batch)))
        existing += len(found.all())

    parameters = [
        {
            **row.fields,
            "natural_key": row.natural_key,
            "raw": row.raw,
            "first_file_id": file_id,
            "last_file_id": file_id,
        }
        for row in ordered
    ]
    # Insert into the Core table: the ORM's bulk path starts a new batch whenever
    # the set of NULL columns changes, which here is nearly every row.
    table = model.metadata.tables[model.__tablename__]
    statement = insert(table)
    # Everything the file supplies is overwritten; identity and first_file_id stay.
    keep = {"natural_key", "first_file_id"}
    changes: dict[str, object] = {
        name: statement.excluded[name] for name in parameters[0] if name not in keep
    }
    changes["revision"] = table.c.revision + 1
    # RETURNING makes SQLAlchemy batch the rows into multi-row INSERTs; without
    # it every row is its own round trip.
    upserting = statement.on_conflict_do_update(index_elements=["natural_key"], set_=changes)
    session.execute(upserting.returning(table.c.id), parameters).all()
    return UpsertCounts(inserted=len(ordered) - existing, updated=existing)
