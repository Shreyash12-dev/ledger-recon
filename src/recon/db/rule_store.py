"""The Postgres side of ``recon.rules.loader.RuleSetStore``."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from recon.db.models import RuleSetRecord


class DbRuleSetStore:
    def __init__(self, session: Session) -> None:
        self._session = session

    def insert_if_absent(
        self, rule_set_id: str, version: str, config_hash: str, resolved: Mapping[str, object]
    ) -> str:
        # Insert first, then read: two processes publishing at once both end up
        # comparing against whichever row won.
        self._session.execute(
            insert(RuleSetRecord)
            .values(
                id=rule_set_id, version=version, config_hash=config_hash, resolved=dict(resolved)
            )
            .on_conflict_do_nothing()
        )
        return self._session.scalars(
            select(RuleSetRecord.config_hash).where(
                RuleSetRecord.id == rule_set_id, RuleSetRecord.version == version
            )
        ).one()
