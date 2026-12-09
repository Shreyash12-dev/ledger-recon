"""Verify the audit chain: walk it from the genesis event and name the first event that fails.

    uv run python -m recon.audit.verify

Exit status 0 means the chain is intact, 1 means it is broken and the output
names the first sequence number that fails, and 2 means it could not be
checked at all (no database, or a schema this code does not know). "Could not
check" is never reported as either of the other two.

The whole chain is read in one read-only snapshot, so events appended while it
runs do not make it disagree with itself. On success it prints the head's seq
and hash: write those down somewhere else, because an event removed from the
very end of a chain leaves no trace in what remains.
"""

from __future__ import annotations

from collections.abc import Iterator

import typer
from sqlalchemy import Connection, Engine, select
from sqlalchemy.exc import SQLAlchemyError

from recon.audit.chain import ChainedEvent, ChainReport, walk
from recon.db.models import AuditEvent
from recon.db.schema_version import SchemaOutOfDateError, assert_schema_current
from recon.db.session import make_engine

# Rows fetched per round trip: a long chain is streamed, never held in memory whole.
BATCH = 1000
CONNECT_TIMEOUT_SECONDS = 10

EXIT_BROKEN = 1
EXIT_UNCHECKED = 2

app = typer.Typer(add_completion=False)


def read_chain(connection: Connection) -> Iterator[ChainedEvent]:
    """Every stored event, in seq order."""
    rows = connection.execution_options(yield_per=BATCH).execute(
        select(
            AuditEvent.seq,
            AuditEvent.occurred_at,
            AuditEvent.actor,
            AuditEvent.actor_kind,
            AuditEvent.action,
            AuditEvent.subject,
            AuditEvent.run_id,
            AuditEvent.payload,
            AuditEvent.prev_hash,
            AuditEvent.hash,
        ).order_by(AuditEvent.seq)
    )
    for row in rows:
        yield ChainedEvent(
            seq=row.seq,
            occurred_at=row.occurred_at,
            actor=row.actor,
            actor_kind=row.actor_kind,
            action=row.action,
            subject=row.subject,
            run_id=row.run_id,
            payload=row.payload,
            prev_hash=row.prev_hash,
            hash=row.hash,
        )


def verify_chain(engine: Engine) -> ChainReport:
    """Walk the stored chain in a single read-only snapshot."""
    with engine.connect() as connection:
        snapshot = connection.execution_options(isolation_level="REPEATABLE READ")
        with snapshot.begin():
            snapshot.exec_driver_sql("set transaction read only")
            return walk(read_chain(snapshot))


def run_verifier() -> int:
    """Verify the chain in DATABASE_URL, print the outcome, and return the exit status.

    This is the whole of both ``recon verify-audit`` and ``python -m
    recon.audit.verify``, so the two cannot drift apart.
    """
    try:
        engine = make_engine(connect_timeout=CONNECT_TIMEOUT_SECONDS)
        try:
            assert_schema_current(engine)
            report = verify_chain(engine)
        finally:
            engine.dispose()
    except (SchemaOutOfDateError, SQLAlchemyError, OSError) as exc:
        # The driver's message, without SQLAlchemy's SQL and parameter dump.
        message = str(getattr(exc, "orig", None) or exc).strip()
        typer.echo(f"error: could not check the audit chain: {message}", err=True)
        return EXIT_UNCHECKED

    if report.ok:
        head = (
            f", head seq {report.head_seq} hash {report.head_hash}"
            if report.head_seq is not None
            else ""
        )
        typer.echo(f"audit chain intact: verified {report.verified:,} events{head}")
        return 0
    typer.echo(f"audit chain broken at seq {report.broken_at}: {report.reason}")
    typer.echo(f"  expected {report.field} {report.expected}")
    typer.echo(f"  found    {report.field} {report.found}")
    last = f", up to seq {report.head_seq}" if report.head_seq is not None else ""
    typer.echo(f"verified {report.verified:,} events before it{last}")
    return EXIT_BROKEN


@app.command()
def main() -> None:
    """Walk the audit chain from the genesis event and recompute every hash.

    Exits 0 if the chain is intact, 1 at the first event that fails, and 2 if
    the chain could not be checked.
    """
    status = run_verifier()
    if status:
        raise typer.Exit(status)


if __name__ == "__main__":
    app()
