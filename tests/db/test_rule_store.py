"""Published rule sets in Postgres."""

import shutil
from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from recon.db.models import RuleSetRecord
from recon.rules.loader import RuleSetModifiedError, config_hash, load_rule_set, resolved_form
from recon.run.rules import load_published_rules

CONFIG = Path(__file__).resolve().parents[2] / "config"


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    shutil.copytree(CONFIG, tmp_path / "config")
    return tmp_path / "config"


def rule_path(config_dir: Path) -> Path:
    return config_dir / "gateways" / "razorpay.yaml"


def replace_text(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def stored(engine: Engine) -> list[RuleSetRecord]:
    with Session(engine) as session:
        return list(session.scalars(select(RuleSetRecord).order_by(RuleSetRecord.version)))


def test_first_load_stores_the_resolved_rule_set(db: Engine, config_dir: Path) -> None:
    rules = load_published_rules(db, rule_path(config_dir), config_dir)
    [row] = stored(db)
    assert (row.id, row.version) == ("razorpay-domestic", "2026.12.01")
    assert row.config_hash == config_hash(rules)
    assert row.resolved == resolved_form(rules)
    assert "2026-01-26" in row.resolved["holidays"]


def test_reloading_unchanged_or_recommented_is_accepted(db: Engine, config_dir: Path) -> None:
    load_published_rules(db, rule_path(config_dir), config_dir)
    load_published_rules(db, rule_path(config_dir), config_dir)
    replace_text(rule_path(config_dir), "rule_set:", "# a note\nrule_set:")
    load_published_rules(db, rule_path(config_dir), config_dir)
    assert len(stored(db)) == 1


@pytest.mark.parametrize(
    ("relative", "old", "new"),
    [
        ("gateways/razorpay.yaml", "rate_bps: 200 ", "rate_bps: 250 "),
        ("holidays/in-2026.yaml", "2026-12-25", "2026-12-24"),
    ],
)
def test_editing_a_published_version_in_place_is_refused(
    db: Engine, config_dir: Path, relative: str, old: str, new: str
) -> None:
    load_published_rules(db, rule_path(config_dir), config_dir)
    [before] = stored(db)
    replace_text(config_dir / relative, old, new)
    changed = config_hash(load_rule_set(rule_path(config_dir), config_dir))

    with pytest.raises(RuleSetModifiedError) as refused:
        load_published_rules(db, rule_path(config_dir), config_dir)
    assert before.config_hash in str(refused.value)
    assert changed in str(refused.value)
    [after] = stored(db)
    assert (after.config_hash, after.resolved) == (before.config_hash, before.resolved)


def test_a_new_version_sits_beside_the_old_one(db: Engine, config_dir: Path) -> None:
    load_published_rules(db, rule_path(config_dir), config_dir)
    replace_text(rule_path(config_dir), '"2026.12.01"', '"2026.12.02"')
    replace_text(rule_path(config_dir), "rate_bps: 200 ", "rate_bps: 250 ")
    load_published_rules(db, rule_path(config_dir), config_dir)
    assert [row.version for row in stored(db)] == ["2026.12.01", "2026.12.02"]
