"""Breaks in Postgres: one row per break across runs, a state machine, nothing resurrected.

A break's identity is its fingerprint (cause plus subjects, never the amount), so
re-running a day finds the same rows. A resolved break is never reopened: if its
subject comes back, a new break is opened that points at the old one.
"""

from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path

import gen_synthetic as gen
import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from recon.adapters.mapping import load_currencies, load_mapping
from recon.audit.actions import ENGINE_ACTOR, ActorKind
from recon.breaks.detect import detect_breaks
from recon.breaks.lifecycle import BreakState, IllegalTransitionError
from recon.db.models import BreakEvidenceRow, BreakItem, ReconRun
from recon.db.rule_store import DbRuleSetStore
from recon.engine.cascade import run_cascade
from recon.rules.loader import load_rule_set, publish
from recon.rules.schema import RuleSet
from recon.run.breaks import move_break
from recon.run.ingest import ingest_file
from recon.run.match import load_records, run_matching

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config"
RULES = load_rule_set(CONFIG / "gateways" / "razorpay.yaml", CONFIG)
CURRENCIES = load_currencies(CONFIG / "currencies.yaml")
DAY = date(2026, 12, 1)
SOURCES = {
    "ledger.csv": "ledger.yaml",
    "gateway_txn.csv": "gateway_txn.yaml",
    "gateway_payout.csv": "gateway_payout.yaml",
    "bank.csv": "bank_hdfc.yaml",
}


@pytest.fixture(scope="module")
def day_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("day")
    args = [
        "--date", DAY.isoformat(), "--out", str(out), "--txns", "600", "--seed", "23",
        "--difficulty", "normal", "--config-dir", str(CONFIG),
    ]  # fmt: skip
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    return out


@pytest.fixture
def ingested(db: Engine, day_dir: Path) -> Engine:
    for filename, mapping in SOURCES.items():
        ingest_file(db, day_dir / filename, load_mapping(CONFIG / "mappings" / mapping),
                    CURRENCIES, DAY)  # fmt: skip
    return db


def publish_rules(engine: Engine, rules: RuleSet = RULES) -> RuleSet:
    with Session(engine) as session, session.begin():
        publish(rules, DbRuleSetStore(session))
    return rules


def replay_rules(version: str) -> RuleSet:
    """The same rules under another version: a distinct run over the same files."""
    header = RULES.rule_set.model_copy(update={"version": version})
    return RULES.model_copy(update={"rule_set": header})


def move(session: Session, break_id: int, target: BreakState) -> BreakState:
    """A move made by the engine; the audit tests cover who is recorded as moving it."""
    return move_break(session, break_id, target, actor=ENGINE_ACTOR, actor_kind=ActorKind.ENGINE)


def all_breaks(engine: Engine) -> list[BreakItem]:
    with Session(engine) as session:
        return list(session.scalars(select(BreakItem).order_by(BreakItem.id)))


def snapshot(engine: Engine) -> list[tuple[object, ...]]:
    return [
        (b.id, b.fingerprint, b.cause, b.state, b.amount_minor, b.severity, b.opened_run_id)
        for b in all_breaks(engine)
    ]


# --- a run opens its breaks ---------------------------------------------------------------


def test_a_run_opens_one_row_per_detected_break(ingested: Engine) -> None:
    publish_rules(ingested)
    result = run_matching(ingested, DAY, RULES)
    records = load_records(ingested, DAY)
    expected = detect_breaks(records, run_cascade(records, RULES), RULES)
    assert expected

    rows = all_breaks(ingested)
    assert sorted(r.fingerprint for r in rows) == sorted(b.fingerprint for b in expected)
    assert result.breaks == len(expected)
    by_fingerprint = {b.fingerprint: b for b in expected}
    for row in rows:
        found = by_fingerprint[row.fingerprint]
        assert row.cause == found.cause.value
        assert row.amount_minor == found.amount_minor
        assert row.currency == found.currency
        assert row.severity == found.severity.value
        assert row.state == BreakState.OPEN.value
        assert row.classified_by == "rules"
        assert row.opened_run_id == row.last_seen_run_id == result.run_id
        assert row.supersedes is None
        assert row.resolved_at is None
        assert row.opened_at is not None


def test_each_break_stores_its_evidence_and_its_classification(ingested: Engine) -> None:
    publish_rules(ingested)
    result = run_matching(ingested, DAY, RULES)
    with Session(ingested) as session:
        rows = session.scalars(select(BreakEvidenceRow)).all()
        kinds = Counter((r.break_id, r.kind) for r in rows)
        breaks = session.scalars(select(BreakItem)).all()
        assert {r.run_id for r in rows} == {result.run_id}
        for item in breaks:
            assert kinds[item.id, "evidence"] == kinds[item.id, "classification"] == 1
        one = next(r for r in rows if r.kind == "classification")
        assert {"cause", "confidence_permille", "amount_minor", "decomposition", "tried"} <= set(
            one.payload
        )
        evidence = next(r for r in rows if r.kind == "evidence")
        assert {"subjects", "findings", "rejections", "deltas", "rule_values"} <= set(
            evidence.payload
        )
        assert evidence.payload["rule_values"]["config_hash"] == result_hash()


def result_hash() -> str:
    from recon.rules.loader import config_hash  # noqa: PLC0415

    return config_hash(RULES)


def test_the_run_stats_count_its_breaks_by_cause(ingested: Engine) -> None:
    publish_rules(ingested)
    result = run_matching(ingested, DAY, RULES)
    with Session(ingested) as session:
        stats = session.get_one(ReconRun, result.run_id).stats
    assert stats is not None
    counted = Counter(b.cause for b in all_breaks(ingested))
    assert stats["breaks"]["detected"] == sum(counted.values())
    assert stats["breaks"]["opened"] == sum(counted.values())
    assert stats["breaks"]["by_cause"] == dict(sorted(counted.items()))


# --- running twice ------------------------------------------------------------------------


def test_running_the_same_day_again_changes_nothing(ingested: Engine) -> None:
    publish_rules(ingested)
    first = run_matching(ingested, DAY, RULES)
    before = snapshot(ingested)
    again = run_matching(ingested, DAY, RULES)
    assert not again.created
    assert again.breaks == first.breaks
    assert snapshot(ingested) == before


def test_a_replay_finds_the_same_breaks_and_changes_no_state(ingested: Engine) -> None:
    publish_rules(ingested)
    first = run_matching(ingested, DAY, RULES)
    before = snapshot(ingested)
    with Session(ingested) as session:
        evidence_before = session.scalar(select(func.count()).select_from(BreakEvidenceRow))
    assert before

    replay = publish_rules(ingested, replay_rules("2026.12.99"))
    second = run_matching(ingested, DAY, replay)
    assert second.created
    assert second.run_id != first.run_id

    assert snapshot(ingested) == before  # no new rows, no changed state, amount or owner run
    rows = all_breaks(ingested)
    assert {r.last_seen_run_id for r in rows} == {second.run_id}
    assert {r.opened_run_id for r in rows} == {first.run_id}
    assert {r.state for r in rows} == {BreakState.OPEN.value}
    with Session(ingested) as session:
        evidence_after = session.scalar(select(func.count()).select_from(BreakEvidenceRow))
        stats = session.get_one(ReconRun, second.run_id).stats
    assert evidence_before is not None
    assert evidence_after == evidence_before * 2  # new evidence appended, nothing rewritten
    assert stats is not None
    assert stats["breaks"]["opened"] == 0
    assert stats["breaks"]["seen"] == len(before)


# --- resolved is terminal -----------------------------------------------------------------


def test_a_resolved_break_whose_subject_reappears_gets_a_new_break_not_a_reopen(
    ingested: Engine,
) -> None:
    publish_rules(ingested)
    first = run_matching(ingested, DAY, RULES)
    before = all_breaks(ingested)
    target = before[0]
    with Session(ingested) as session, session.begin():
        move(session, target.id, BreakState.AUTO_RESOLVED)

    replay = publish_rules(ingested, replay_rules("2026.12.99"))
    second = run_matching(ingested, DAY, replay)

    rows = all_breaks(ingested)
    assert len(rows) == len(before) + 1
    same = [r for r in rows if r.fingerprint == target.fingerprint]
    assert len(same) == 2
    old, new = sorted(same, key=lambda r: r.id)

    # The resolved break is exactly as it was left: not reopened, not even touched.
    assert old.id == target.id
    assert old.state == BreakState.AUTO_RESOLVED.value
    assert old.resolved_at is not None
    assert old.last_seen_run_id == first.run_id

    assert new.state == BreakState.OPEN.value
    assert new.supersedes == old.id
    assert new.opened_run_id == new.last_seen_run_id == second.run_id
    assert new.cause == old.cause
    assert new.resolved_at is None

    # Every other break was simply seen again.
    others = [r for r in rows if r.fingerprint != target.fingerprint]
    assert {r.state for r in others} == {BreakState.OPEN.value}
    assert {r.last_seen_run_id for r in others} == {second.run_id}


def test_a_later_run_sees_the_new_break_and_does_not_open_a_third(ingested: Engine) -> None:
    publish_rules(ingested)
    run_matching(ingested, DAY, RULES)
    target = all_breaks(ingested)[0]
    with Session(ingested) as session, session.begin():
        move(session, target.id, BreakState.AUTO_RESOLVED)
    run_matching(ingested, DAY, publish_rules(ingested, replay_rules("2026.12.98")))
    count = len(all_breaks(ingested))

    third = run_matching(ingested, DAY, publish_rules(ingested, replay_rules("2026.12.99")))
    rows = all_breaks(ingested)
    assert len(rows) == count
    live = [r for r in rows if r.fingerprint == target.fingerprint and r.resolved_at is None]
    assert len(live) == 1
    assert live[0].last_seen_run_id == third.run_id


# --- the state machine at the boundary ----------------------------------------------------


def one_break(engine: Engine) -> int:
    publish_rules(engine)
    run_matching(engine, DAY, RULES)
    return all_breaks(engine)[0].id


def state_of(engine: Engine, break_id: int) -> tuple[str, object]:
    with Session(engine) as session:
        row = session.get_one(BreakItem, break_id)
        return row.state, row.resolved_at


def test_a_break_moves_along_the_table_and_resolution_is_timestamped(ingested: Engine) -> None:
    break_id = one_break(ingested)
    for target in (BreakState.TRIAGED, BreakState.PROPOSED, BreakState.AWAITING_APPROVAL):
        with Session(ingested) as session, session.begin():
            assert move(session, break_id, target) is target
        assert state_of(ingested, break_id) == (target.value, None)
    for target in (BreakState.APPROVED, BreakState.POSTED):
        with Session(ingested) as session, session.begin():
            move(session, break_id, target)
    state, resolved_at = state_of(ingested, break_id)
    assert state == BreakState.POSTED.value
    assert resolved_at is not None


def test_a_move_outside_the_table_raises_and_changes_nothing(ingested: Engine) -> None:
    break_id = one_break(ingested)
    with pytest.raises(IllegalTransitionError), Session(ingested) as session, session.begin():
        move(session, break_id, BreakState.POSTED)  # open cannot jump to posted
    assert state_of(ingested, break_id) == (BreakState.OPEN.value, None)


def test_nothing_leaves_a_resolved_break(ingested: Engine) -> None:
    break_id = one_break(ingested)
    with Session(ingested) as session, session.begin():
        move(session, break_id, BreakState.AUTO_RESOLVED)
    resolved = state_of(ingested, break_id)
    for target in BreakState:
        with pytest.raises(IllegalTransitionError), Session(ingested) as session, session.begin():
            move(session, break_id, target)
    assert state_of(ingested, break_id) == resolved


def test_moving_a_break_that_does_not_exist_is_an_error(ingested: Engine) -> None:
    with pytest.raises(LookupError, match="999999"), Session(ingested) as session, session.begin():
        move(session, 999_999, BreakState.TRIAGED)


# --- what the schema itself guarantees ------------------------------------------------------


def insert_break(session: Session, fingerprint: str, state: str, run_id: int) -> None:
    session.execute(
        text(
            "insert into break_item (fingerprint, cause, classified_by, severity, amount_minor,"
            " currency, state, opened_run_id, last_seen_run_id)"
            " values (:f, 'FEE', 'rules', 'low', -1, 'INR', :s, :r, :r)"
        ),
        {"f": fingerprint, "s": state, "r": run_id},
    )


def test_two_live_breaks_cannot_share_a_fingerprint_but_a_resolved_one_may(
    ingested: Engine,
) -> None:
    publish_rules(ingested)
    run_id = run_matching(ingested, DAY, RULES).run_id
    fingerprint = "f" * 64
    with Session(ingested) as session, session.begin():
        insert_break(session, fingerprint, "auto_resolved", run_id)
        insert_break(session, fingerprint, "open", run_id)  # a new break beside a resolved one
    with pytest.raises(IntegrityError), Session(ingested) as session, session.begin():
        insert_break(session, fingerprint, "triaged", run_id)  # a second live one is refused


def test_the_schema_refuses_a_state_or_cause_it_does_not_know(ingested: Engine) -> None:
    publish_rules(ingested)
    run_id = run_matching(ingested, DAY, RULES).run_id
    with pytest.raises(IntegrityError), Session(ingested) as session, session.begin():
        insert_break(session, "a" * 64, "reopened", run_id)
    with pytest.raises(IntegrityError), Session(ingested) as session, session.begin():
        session.execute(
            text(
                "insert into break_item (fingerprint, cause, classified_by, severity,"
                " amount_minor, currency, state, opened_run_id, last_seen_run_id)"
                " values (:f, 'GREMLINS', 'rules', 'low', 1, 'INR', 'open', :r, :r)"
            ),
            {"f": "b" * 64, "r": run_id},
        )


# --- a failed run keeps no breaks ----------------------------------------------------------


def test_a_run_that_fails_while_opening_breaks_keeps_none_of_them(
    ingested: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_rules(ingested)

    def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the break step failed")

    monkeypatch.setattr("recon.run.match.record_breaks", explode)
    with pytest.raises(RuntimeError, match="break step"):
        run_matching(ingested, DAY, RULES)
    assert all_breaks(ingested) == []
    with Session(ingested) as session:
        (run,) = session.scalars(select(ReconRun)).all()
        assert run.status == "failed"
