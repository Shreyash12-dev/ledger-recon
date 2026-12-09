"""The allocation invariants, asserted by a check query before a run commits.

A per-row trigger would be too slow at a hundred thousand members, so the run
checks the groups it is about to commit in two set-based queries instead.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import gen_synthetic as gen
import pytest
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from recon.adapters.mapping import load_currencies, load_mapping
from recon.db.models import MatchGroupRow, ReconRun
from recon.engine import cascade
from recon.engine.model import Leg, Role, make_group
from recon.rules.loader import load_rule_set
from recon.run.allocation_check import AllocationInvariantError, allocation_violations
from recon.run.ingest import ingest_file
from recon.run.match import run_matching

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
def hard_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("hard")
    args = [
        "--date", DAY.isoformat(), "--out", str(out), "--txns", "1600", "--seed", "19",
        "--difficulty", "hard", "--config-dir", str(CONFIG),
    ]  # fmt: skip
    result = CliRunner().invoke(gen.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    return out


@pytest.fixture
def ingested(db: Engine, hard_dir: Path) -> Engine:
    from recon.db.rule_store import DbRuleSetStore  # noqa: PLC0415
    from recon.rules.loader import publish  # noqa: PLC0415

    for filename, mapping in SOURCES.items():
        ingest_file(db, hard_dir / filename, load_mapping(CONFIG / "mappings" / mapping),
                    CURRENCIES, DAY)  # fmt: skip
    with Session(db) as session, session.begin():
        publish(RULES, DbRuleSetStore(session))
    return db


def all_fingerprints(session: Session) -> list[str]:
    return list(session.scalars(select(MatchGroupRow.fingerprint)))


def test_a_hard_day_commits_with_payout_groups_and_no_violations(ingested: Engine) -> None:
    result = run_matching(ingested, DAY, RULES)
    with Session(ingested) as session:
        rows = session.execute(
            select(MatchGroupRow.leg, func.count()).group_by(MatchGroupRow.leg)
        ).tuples()
        legs = dict(rows.all())
        assert legs[Leg.GATEWAY_PAYOUT.value] == 4
        assert allocation_violations(session, all_fingerprints(session), RULES) == []
        assert session.get_one(ReconRun, result.run_id).status == "complete"


def test_the_check_finds_a_record_allocated_twice(ingested: Engine) -> None:
    run_matching(ingested, DAY, RULES)
    with Session(ingested) as session, session.begin():
        # Copy one split-refund row into a second group, doubling its allocation.
        row = session.execute(
            text(
                "select mm.group_id, mm.record_type, mm.record_id, mm.natural_key, mm.role,"
                " mm.allocated_minor from match_member mm join match_group g on g.id = mm.group_id"
                " where g.leg = 'gateway_payout' and mm.natural_key like 'gw:razorpay:rfnd_%'"
                " order by mm.natural_key, g.fingerprint limit 1"
            )
        ).one()
        other = session.scalar(
            text(
                "select id from match_group where leg = 'gateway_payout' and id <> :id"
                " and not exists (select 1 from match_member where group_id = match_group.id"
                " and natural_key = :key) order by fingerprint limit 1"
            ),
            {"id": row.group_id, "key": row.natural_key},
        )
        session.execute(
            text(
                "insert into match_member (group_id, record_type, record_id, natural_key, role,"
                " allocated_minor) values (:g, :t, :r, :k, :role, :a)"
            ),
            {"g": other, "t": row.record_type, "r": row.record_id, "k": row.natural_key,
             "role": row.role, "a": row.allocated_minor * 50},
        )  # fmt: skip
        violations = allocation_violations(session, all_fingerprints(session), RULES)
    kinds = {(v.kind.value, v.subject) for v in violations}
    assert ("over_allocated", row.natural_key) in kinds
    # The group that received the extra row no longer balances either.
    assert "residual_misstated" in {v.kind.value for v in violations}


def test_a_run_whose_groups_break_the_invariant_does_not_commit(
    ingested: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = cascade.run_cascade

    def corrupted(records: object, rules: object) -> cascade.CascadeResult:
        result = real(records, rules)  # type: ignore[arg-type]
        group = next(g for g in result.groups if g.leg is Leg.GATEWAY_PAYOUT)
        member = next(m for m in group.members if m.role is Role.PRINCIPAL
                      and m.natural_key.startswith("gw:"))  # fmt: skip
        doubled = replace(member, allocated_minor=member.allocated_minor * 2)
        members = [doubled if m == member else m for m in group.members]
        bad = make_group(group.leg, group.stage, RULES, members,
                         residual_minor=group.residual_minor,
                         confidence_permille=group.confidence_permille)  # fmt: skip
        groups = tuple(bad if g is group else g for g in result.groups)
        return replace(result, groups=groups)

    monkeypatch.setattr("recon.run.match.run_cascade", corrupted)
    with pytest.raises(AllocationInvariantError, match="over_allocated"):
        run_matching(ingested, DAY, RULES)
    with Session(ingested) as session:
        assert session.scalar(select(func.count()).select_from(MatchGroupRow)) == 0
        (run,) = session.scalars(select(ReconRun)).all()
        assert run.status == "failed"
