"""The audit log in Postgres: append-only, hash-chained, and written with the change it records.

Two layers stop the application altering the log, and they fail differently:
the grant refuses the application role outright, and the trigger refuses
everyone else who has not deliberately switched it off. A superuser can switch
it off, and the verifier is what catches that.
"""

from __future__ import annotations

import re
import threading
from collections import Counter
from pathlib import Path

import gen_synthetic as gen
import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.orm import Session
from typer.testing import CliRunner, Result

from recon.audit import verify
from recon.audit.actions import ENGINE_ACTOR, Action, ActorKind
from recon.audit.chain import canonical_json
from recon.audit.events import AuditError, NewEvent, append, append_many
from recon.audit.verify import verify_chain
from recon.breaks.lifecycle import BreakState, IllegalTransitionError
from recon.cli import app
from recon.db.models import (
    AuditEvent,
    BreakEvidenceRow,
    BreakItem,
    MatchGroupRow,
    ReconRun,
    RuleSetRecord,
    SourceFile,
)
from recon.db.session import APP_ROLE
from recon.run.breaks import move_break

CONFIG = Path(__file__).resolve().parents[2] / "config"
DATE = "2026-12-01"


# --- fixtures -----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def day_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("day")
    args = [
        "--date", DATE, "--out", str(out), "--txns", "300", "--seed", "11",
        "--difficulty", "normal", "--config-dir", str(CONFIG),
    ]  # fmt: skip
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    return out


@pytest.fixture
def cli_db(db: Engine, monkeypatch: pytest.MonkeyPatch) -> Engine:
    monkeypatch.setenv("DATABASE_URL", db.url.render_as_string(hide_password=False))
    monkeypatch.setenv("COLUMNS", "200")
    return db


def ingest(day_dir: Path) -> Result:
    return CliRunner().invoke(
        app, ["ingest", str(day_dir), "--date", DATE, "--config-dir", str(CONFIG)]
    )


def match() -> Result:
    return CliRunner().invoke(app, ["match", "--date", DATE, "--config-dir", str(CONFIG)])


def run_verify() -> Result:
    """``recon verify-audit``, the command an operator runs."""
    return CliRunner().invoke(app, ["verify-audit"])


def stored_hash(engine: Engine, seq: int) -> str:
    with Session(engine) as session:
        return session.scalars(select(AuditEvent.hash).where(AuditEvent.seq == seq)).one()


@pytest.fixture
def ran(cli_db: Engine, day_dir: Path) -> Engine:
    """A generated day, ingested and matched through the CLI, with one break resolved."""
    result = ingest(day_dir)
    assert result.exit_code == 0, result.output
    result = match()
    assert result.exit_code == 0, result.output
    with Session(cli_db) as session, session.begin():
        first = session.scalars(select(BreakItem.id).order_by(BreakItem.fingerprint)).first()
        assert first is not None
        move_break(session, first, BreakState.TRIAGED, actor="analyst@example.com",
                   actor_kind=ActorKind.HUMAN)  # fmt: skip
        move_break(session, first, BreakState.AUTO_RESOLVED, actor=ENGINE_ACTOR,
                   actor_kind=ActorKind.ENGINE)  # fmt: skip
    return cli_db


def count(engine: Engine, model: type[object]) -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def actions(engine: Engine) -> Counter[str]:
    with Session(engine) as session:
        return Counter(session.scalars(select(AuditEvent.action)))


def middle_seq(engine: Engine, action: Action) -> int:
    with Session(engine) as session:
        seqs = list(
            session.scalars(
                select(AuditEvent.seq).where(AuditEvent.action == action).order_by(AuditEvent.seq)
            )
        )
    assert len(seqs) >= 3, f"need at least three {action} events, got {len(seqs)}"
    return seqs[len(seqs) // 2]


def seq_after(engine: Engine, seq: int) -> int:
    with Session(engine) as session:
        found = session.scalar(select(func.min(AuditEvent.seq)).where(AuditEvent.seq > seq))
    assert found is not None
    return found


def as_superuser_bypassing_the_trigger(owner: Engine, statement: str, **params: object) -> None:
    """What the demo does: a superuser switches triggers off for one transaction."""
    with owner.begin() as connection:
        assert connection.scalar(text("select rolsuper from pg_roles where rolname = current_user"))
        connection.execute(text("set local session_replication_role = replica"))
        connection.execute(text(statement), params)


# --- a clean run verifies -----------------------------------------------------------------


def test_verify_exits_0_on_a_clean_run_of_generated_data(ran: Engine) -> None:
    result = run_verify()
    assert result.exit_code == 0, result.output
    total = count(ran, AuditEvent)
    assert total > 0
    assert "intact" in result.output
    assert f"verified {total:,} events" in result.output


def test_the_standalone_verifier_says_exactly_what_the_command_says(ran: Engine) -> None:
    # python -m recon.audit.verify and recon verify-audit share one implementation.
    standalone = CliRunner().invoke(verify.app, [])
    command = run_verify()
    assert (standalone.exit_code, standalone.output) == (command.exit_code, command.output)


def test_verify_exits_0_on_an_empty_log(cli_db: Engine) -> None:
    result = run_verify()
    assert result.exit_code == 0, result.output
    assert "0 events" in result.output


def test_every_state_change_in_a_run_has_its_event(ran: Engine) -> None:
    seen = actions(ran)
    assert seen[Action.FILE_INGESTED] == count(ran, SourceFile) == 4
    assert seen[Action.RULE_SET_PUBLISHED] == count(ran, RuleSetRecord) == 1
    assert seen[Action.RUN_STARTED] == seen[Action.RUN_COMPLETED] == count(ran, ReconRun) == 1
    assert seen[Action.GROUP_MATCHED] == count(ran, MatchGroupRow) > 0
    assert seen[Action.BREAK_OPENED] == count(ran, BreakItem) > 0
    assert seen[Action.BREAK_EVIDENCE_ADDED] == count(ran, BreakEvidenceRow) > 0
    assert seen[Action.BREAK_TRANSITIONED] == 1
    assert seen[Action.BREAK_RESOLVED] == 1
    assert Action.RUN_FAILED not in seen


@pytest.mark.parametrize(
    ("table", "action", "join"),
    [
        ("source_file", "file_ingested", "(e.payload->>'file_id')::bigint = s.id"),
        ("rule_set", "rule_set_published", "e.payload->>'rule_set_id' = s.id"),
        ("recon_run", "run_completed", "e.run_id = s.id"),
        ("match_group", "group_matched", "(e.payload->>'group_id')::bigint = s.id"),
        ("break_evidence", "break_evidence_added", "(e.payload->>'evidence_id')::bigint = s.id"),
    ],
)
def test_each_change_and_its_event_were_written_by_one_transaction(
    ran: Engine, table: str, action: str, join: str
) -> None:
    # xmin is the id of the transaction that wrote a row version: Postgres's own
    # record, not ours. Equal xmin means the change and its event committed together.
    with ran.connect() as connection:
        pairs = connection.execute(
            text(
                f"select s.xmin::text, e.xmin::text from {table} s"  # noqa: S608 -- fixed names
                f" join audit_event e on e.action = :action and {join}"
            ),
            {"action": action},
        ).all()
        rows = connection.scalar(text(f"select count(*) from {table}"))  # noqa: S608
    assert len(pairs) == rows > 0
    assert all(row_xid == event_xid for row_xid, event_xid in pairs)


def test_a_break_and_its_opening_event_were_written_by_one_transaction(ran: Engine) -> None:
    # One break was moved after the run, which gave it a newer row version; skip it.
    with ran.connect() as connection:
        pairs = connection.execute(
            text(
                "select b.xmin::text, e.xmin::text from break_item b"
                " join audit_event e on e.action = 'break_opened'"
                " and (e.payload->>'break_id')::bigint = b.id"
                " where b.state = 'open'"
            )
        ).all()
    assert pairs
    assert all(row_xid == event_xid for row_xid, event_xid in pairs)


def test_events_are_attributed_and_carry_their_run(ran: Engine) -> None:
    with Session(ran) as session:
        run_id = session.scalars(select(ReconRun.id)).one()
        rows = session.scalars(select(AuditEvent).order_by(AuditEvent.seq)).all()
    for row in rows:
        if row.action in {Action.FILE_INGESTED, Action.RULE_SET_PUBLISHED}:
            assert row.run_id is None
        elif row.action in {Action.BREAK_TRANSITIONED, Action.BREAK_RESOLVED}:
            continue  # a move made outside a run
        else:
            assert row.run_id == run_id, row.action
    humans = [row for row in rows if row.actor_kind == ActorKind.HUMAN]
    assert [(h.actor, h.action) for h in humans] == [
        ("analyst@example.com", Action.BREAK_TRANSITIONED)
    ]


def test_break_events_name_the_break_by_fingerprint(ran: Engine) -> None:
    with Session(ran) as session:
        fingerprints = set(session.scalars(select(BreakItem.fingerprint)))
        subjects = set(
            session.scalars(
                select(AuditEvent.subject).where(AuditEvent.action == Action.BREAK_OPENED)
            )
        )
    assert subjects == {f"break:{fp}" for fp in fingerprints}


def test_evidence_events_hash_the_evidence_they_describe(ran: Engine) -> None:
    with Session(ran) as session:
        evidence = {row.id: row.payload for row in session.scalars(select(BreakEvidenceRow))}
        events = session.scalars(
            select(AuditEvent.payload).where(AuditEvent.action == Action.BREAK_EVIDENCE_ADDED)
        ).all()
    import hashlib  # noqa: PLC0415 -- only this test recomputes a digest

    for payload in events:
        stored = evidence[payload["evidence_id"]]
        digest = hashlib.sha256(canonical_json(stored).encode("ascii")).hexdigest()
        assert payload["evidence_sha256"] == digest


def test_doing_nothing_again_records_nothing(ran: Engine, day_dir: Path) -> None:
    before = count(ran, AuditEvent)
    assert ingest(day_dir).exit_code == 0  # every file is a repeat: a no-op
    assert match().exit_code == 0  # the same run again: a no-op
    assert count(ran, AuditEvent) == before
    assert run_verify().exit_code == 0


# --- the log cannot be changed ------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "update audit_event set actor = 'mallory' where seq = (select min(seq) from audit_event)",
        "delete from audit_event where seq = (select min(seq) from audit_event)",
        "truncate audit_event",
    ],
)
def test_an_update_on_audit_event_raises_from_the_trigger(
    ran: Engine, owner: Engine, statement: str
) -> None:
    # As the owner and superuser, so the grant does not get in first: this is the trigger.
    before = count(ran, AuditEvent)
    with pytest.raises(DBAPIError, match="audit_event is append-only"), owner.begin() as c:
        c.execute(text(statement))
    assert count(ran, AuditEvent) == before


@pytest.mark.parametrize(
    "statement",
    [
        "update audit_event set actor = 'mallory'",
        "delete from audit_event",
        "truncate audit_event",
    ],
)
def test_the_application_role_is_refused_by_the_grant(ran: Engine, statement: str) -> None:
    with pytest.raises(ProgrammingError, match="permission denied"), ran.begin() as c:
        c.execute(text(statement))


def test_the_application_role_cannot_switch_the_trigger_off(ran: Engine) -> None:
    with pytest.raises(DBAPIError, match=r"permission denied|must be"), ran.begin() as c:
        c.execute(text("set local session_replication_role = replica"))
    with pytest.raises(ProgrammingError, match="must be owner"), ran.begin() as c:
        c.execute(text("alter table audit_event disable trigger audit_event_no_change"))


def test_the_application_runs_as_an_unprivileged_role(db: Engine) -> None:
    with db.connect() as connection:
        user, is_super = connection.execute(
            text("select current_user, rolsuper from pg_roles where rolname = current_user")
        ).one()
    assert user == APP_ROLE
    assert is_super is False


# --- tampering is detected ----------------------------------------------------------------


def flip_one_digit(payload_text: str) -> str:
    """The payload with its first digit changed to another digit: one byte, still valid JSON."""
    found = re.search(r"[0-9]", payload_text)
    assert found is not None
    digit = int(found.group())
    replacement = str(digit % 9 + 1)  # 0..9 -> 1..9, never itself, never a leading zero
    return payload_text[: found.start()] + replacement + payload_text[found.end() :]


def test_altering_one_payload_byte_is_detected_at_its_seq(ran: Engine, owner: Engine) -> None:
    target = middle_seq(ran, Action.BREAK_OPENED)
    with owner.connect() as connection:
        original = connection.scalar(
            text("select payload::text from audit_event where seq = :seq"), {"seq": target}
        )
    assert isinstance(original, str)
    altered = flip_one_digit(original)
    assert len(altered) == len(original)
    assert sum(a != b for a, b in zip(original, altered, strict=True)) == 1

    as_superuser_bypassing_the_trigger(
        owner,
        "update audit_event set payload = cast(:payload as jsonb) where seq = :seq",
        payload=altered,
        seq=target,
    )

    result = run_verify()
    assert result.exit_code == 1, result.output
    assert f"broken at seq {target}" in result.output
    assert "altered" in result.output
    report = verify_chain(ran)
    assert report.broken_at == target
    # The stored hash was not touched, so it is what was found; the recomputed one differs.
    assert report.found == stored_hash(ran, target)
    assert report.expected is not None
    assert report.expected != report.found
    assert f"expected hash {report.expected}" in result.output
    assert f"found    hash {report.found}" in result.output
    assert f"verified {report.verified:,} events before it" in result.output
    assert report.verified == target - 1  # a wiped database numbers from 1, with no gaps


def test_deleting_a_middle_row_is_detected(ran: Engine, owner: Engine) -> None:
    target = middle_seq(ran, Action.GROUP_MATCHED)
    following = seq_after(ran, target)
    before_target = stored_hash(ran, target - 1)
    deleted_hash = stored_hash(ran, target)
    as_superuser_bypassing_the_trigger(
        owner, "delete from audit_event where seq = :seq", seq=target
    )

    result = run_verify()
    assert result.exit_code == 1, result.output
    assert f"broken at seq {following}" in result.output
    # The next event expected its predecessor to be the deleted one.
    assert f"expected prev_hash {before_target}" in result.output
    assert f"found    prev_hash {deleted_hash}" in result.output
    assert verify_chain(ran).broken_at == following


def test_deleting_the_genesis_row_is_detected(ran: Engine, owner: Engine) -> None:
    as_superuser_bypassing_the_trigger(
        owner, "delete from audit_event where seq = (select min(seq) from audit_event)"
    )
    result = run_verify()
    assert result.exit_code == 1, result.output
    assert "genesis" in result.output


def test_verify_reports_an_unreachable_database_as_its_own_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nothing listens on port 1. "Could not check" must not look like "clean" or "broken".
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://recon:recon@127.0.0.1:1/recon")
    result = run_verify()
    assert result.exit_code == 2, result.output


# --- written in the same transaction ------------------------------------------------------


def test_a_failed_audit_write_rolls_back_the_ingest(
    cli_db: Engine, day_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit write failed")

    monkeypatch.setattr("recon.run.ingest.append", refuse)
    result = ingest(day_dir)
    assert result.exit_code != 0
    assert count(cli_db, SourceFile) == 0
    assert count(cli_db, AuditEvent) == 0


def test_a_failed_audit_write_rolls_back_the_run(
    cli_db: Engine, day_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ingest(day_dir).exit_code == 0

    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit write failed")

    monkeypatch.setattr("recon.run.breaks.append_many", refuse)
    result = match()
    assert result.exit_code != 0
    assert count(cli_db, BreakItem) == 0
    assert count(cli_db, MatchGroupRow) == 0
    with Session(cli_db) as session:
        assert session.scalars(select(ReconRun.status)).one() == "failed"
    seen = actions(cli_db)
    assert seen[Action.RUN_STARTED] == seen[Action.RUN_FAILED] == 1
    assert Action.GROUP_MATCHED not in seen
    assert Action.RUN_COMPLETED not in seen
    assert run_verify().exit_code == 0


def test_an_event_rolled_back_with_its_change_leaves_the_chain_intact(db: Engine) -> None:
    with Session(db) as session, session.begin():
        append(session, ENGINE_ACTOR, ActorKind.ENGINE, Action.RUN_STARTED, "run:a", None, {})
    with Session(db) as session:
        session.begin()
        append(session, ENGINE_ACTOR, ActorKind.ENGINE, Action.RUN_STARTED, "run:b", None, {})
        session.rollback()
    with Session(db) as session, session.begin():
        append(session, ENGINE_ACTOR, ActorKind.ENGINE, Action.RUN_STARTED, "run:c", None, {})
    report = verify_chain(db)
    assert report.ok, report.reason
    assert report.checked == 2


def test_append_refuses_to_run_outside_a_transaction(db: Engine) -> None:
    with Session(db) as session, pytest.raises(AuditError, match="transaction"):
        append(session, ENGINE_ACTOR, ActorKind.ENGINE, Action.RUN_STARTED, "run:x", None, {})


def test_an_illegal_move_writes_no_event(ran: Engine) -> None:
    before = count(ran, AuditEvent)
    with Session(ran) as session, session.begin():
        break_id = session.scalars(select(BreakItem.id).where(BreakItem.state == "open")).first()
        assert break_id is not None
        with pytest.raises(IllegalTransitionError):
            move_break(session, break_id, BreakState.POSTED, actor=ENGINE_ACTOR,
                       actor_kind=ActorKind.ENGINE)  # fmt: skip
    assert count(ran, AuditEvent) == before


# --- the chain survives concurrency and awkward payloads ----------------------------------


def test_concurrent_writers_still_form_one_chain(db: Engine) -> None:
    writers, transactions, per_transaction = 4, 10, 3
    errors: list[BaseException] = []

    def write(name: str) -> None:
        try:
            for t in range(transactions):
                with Session(db) as session, session.begin():
                    append_many(
                        session,
                        [
                            NewEvent(
                                name,
                                ActorKind.ENGINE,
                                Action.GROUP_MATCHED,
                                f"group:{name}:{t}:{i}",
                                None,
                                {"i": i},
                            )
                            for i in range(per_transaction)
                        ],
                    )
        except BaseException as exc:  # reported to the main thread
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(f"w{n}",)) for n in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    report = verify_chain(db)
    assert report.ok, report.reason
    assert report.checked == writers * transactions * per_transaction


def test_awkward_payloads_round_trip_through_jsonb(db: Engine) -> None:
    payload = {
        "quote": 'say "hi" \\ back',
        "unicode": "caf\u00e9 \u20b9 \U0001f600",
        "control": "line\nnext\ttab\x01\x7f",
        "big": 2**70,
        "negative": -(2**63),
        "nested": {"z": [True, False, None], "a": {"": "empty key"}},
        "empty": {},
    }
    with Session(db) as session, session.begin():
        append(session, ENGINE_ACTOR, ActorKind.ENGINE, Action.BREAK_OPENED, "break:x", None,
               payload)  # fmt: skip
    report = verify_chain(db)
    assert report.ok, report.reason
