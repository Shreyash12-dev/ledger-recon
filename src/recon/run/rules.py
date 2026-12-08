"""Load a rule set for use in a run: validate it, then publish or verify it."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from recon.db.rule_store import DbRuleSetStore
from recon.rules.loader import load_rule_set, publish
from recon.rules.schema import RuleSet


def load_published_rules(engine: Engine, path: Path, config_dir: Path) -> RuleSet:
    """The rule set in ``path``.

    A version seen for the first time is stored with its hash. A version already
    stored under a different hash raises ``RuleSetModifiedError``.
    """
    rules = load_rule_set(path, config_dir)
    with Session(engine) as session, session.begin():
        publish(rules, DbRuleSetStore(session))
    return rules
