"""Ingest one source file: hash, record, parse, quarantine, upsert.

The whole file is one transaction, so a crash leaves nothing half-ingested.
Every ingest that changes anything, a failed one included, appends a
``file_ingested`` audit event in that same transaction. A repeat of a file
already ingested changes nothing and records nothing.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from pathlib import Path

from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from recon.adapters.csv_source import BadRecord, CsvError, Record, read_csv
from recon.adapters.mapping import SourceMapping
from recon.audit.actions import ENGINE_ACTOR, Action, ActorKind, file_subject
from recon.audit.events import append
from recon.canonical.normalize import CanonicalRow, RowError, normalise
from recon.canonical.upsert import upsert
from recon.db.models import CANONICAL_MODELS, QuarantinedRow, SourceFile


class Outcome(StrEnum):
    PARSED = "parsed"  # every row ingested
    PARTIAL = "partial"  # some rows quarantined
    FAILED = "failed"  # nothing ingested
    DUPLICATE = "duplicate"  # these bytes were already ingested: a no-op


@dataclass(frozen=True)
class IngestResult:
    outcome: Outcome
    file_id: int  # for a duplicate, the file it matched
    message: str
    inserted: int = 0
    updated: int = 0
    quarantined: int = 0


def ingest_file(
    engine: Engine,
    path: Path,
    mapping: SourceMapping,
    currencies: Mapping[str, int],
    business_date: date,
) -> IngestResult:
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()  # identity of the file, before any parsing

    with Session(engine) as session, session.begin():
        record = session.scalar(
            select(SourceFile).where(
                SourceFile.source_type == mapping.source_type, SourceFile.sha256 == digest
            )
        )
        if record is not None and record.status != Outcome.FAILED:
            return IngestResult(
                Outcome.DUPLICATE,
                record.id,
                f"{path.name}: no-op, identical to file {record.id} ({record.filename}) "
                f"ingested for {record.business_date}",
            )
        # A failed file ingested nothing, so it may be retried, for example after
        # the mapping is fixed. It keeps its row.
        if record is None:
            record = SourceFile(source_type=mapping.source_type, sha256=digest)
            session.add(record)
        record.source_system = mapping.source_system
        record.filename = path.name
        record.byte_size = len(data)
        record.business_date = business_date
        record.row_count = 0
        record.status = Outcome.FAILED
        session.flush()
        session.execute(delete(QuarantinedRow).where(QuarantinedRow.file_id == record.id))
        result = _parse_and_upsert(session, record, data, path, mapping, currencies)
        session.flush()
        append(
            session,
            ENGINE_ACTOR,
            ActorKind.ENGINE,
            Action.FILE_INGESTED,
            file_subject(record.source_type, record.sha256),
            None,
            {
                "file_id": record.id,
                "source_type": record.source_type,
                "source_system": record.source_system,
                "sha256": record.sha256,
                "filename": record.filename,
                "byte_size": record.byte_size,
                "business_date": record.business_date,
                "row_count": record.row_count,
                "status": record.status,
                "inserted": result.inserted,
                "updated": result.updated,
                "quarantined": result.quarantined,
            },
        )
        return result


def _parse_and_upsert(  # noqa: PLR0913, PLR0917 -- ingest_file's own inputs, passed through
    session: Session,
    record: SourceFile,
    data: bytes,
    path: Path,
    mapping: SourceMapping,
    currencies: Mapping[str, int],
) -> IngestResult:
    """Parse ``data`` into canonical records and quarantine, updating ``record`` as it goes."""
    try:
        content = read_csv(data)
    except CsvError as exc:
        return IngestResult(Outcome.FAILED, record.id, f"{path.name}: {exc}")
    record.row_count = len(content.records) + len(content.bad)

    missing = [name for name in mapping.required_columns() if name not in content.header]
    if missing:
        return IngestResult(
            Outcome.FAILED,
            record.id,
            f"{path.name}: missing required column(s): {', '.join(missing)}",
        )

    rows, bad = _canonicalise(content.records, mapping, currencies)
    bad = sorted([*content.bad, *bad], key=lambda item: item.line_no)
    counts = upsert(session, CANONICAL_MODELS[mapping.source_type], rows, record.id)
    session.add_all(
        QuarantinedRow(file_id=record.id, line_no=b.line_no, raw=b.raw, reason=b.reason)
        for b in bad
    )
    record.status = Outcome.PARTIAL if bad else Outcome.PARSED
    return IngestResult(
        Outcome(record.status),
        record.id,
        f"{path.name}: {counts.inserted} new, {counts.updated} updated, {len(bad)} quarantined",
        inserted=counts.inserted,
        updated=counts.updated,
        quarantined=len(bad),
    )


def _canonicalise(
    records: Sequence[Record], mapping: SourceMapping, currencies: Mapping[str, int]
) -> tuple[list[CanonicalRow], list[BadRecord]]:
    """Normalise every record, and settle natural keys that appear more than once."""
    by_key: dict[str, list[tuple[Record, CanonicalRow]]] = {}
    bad: list[BadRecord] = []
    for record in records:
        try:
            row = normalise(record.values, mapping, currencies)
        except RowError as exc:
            bad.append(BadRecord(record.line_no, record.raw, str(exc)))
            continue
        by_key.setdefault(row.natural_key, []).append((record, row))

    rows: list[CanonicalRow] = []
    for key, repeated in sorted(by_key.items()):
        # Order by content, so which row is kept does not depend on the file's order.
        found = sorted(repeated, key=lambda item: (item[0].raw, item[0].line_no))
        first_record, first = found[0]
        if all(row.fields == first.fields for _, row in found):
            rows.append(first)
            bad.extend(
                BadRecord(r.line_no, r.raw, f"repeats {key} from line {first_record.line_no}")
                for r, _ in found[1:]
            )
        else:
            # Picking one would make the result depend on row order.
            lines = ", ".join(str(r.line_no) for r, _ in found)
            bad.extend(
                BadRecord(r.line_no, r.raw, f"conflicting rows for {key} on lines {lines}")
                for r, _ in found
            )
    return rows, bad
