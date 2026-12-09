"""The Postgres side of ``recon.rules.loader.RuleSetStore``."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from recon.audit.actions import ENGINE_ACTOR, Action, ActorKind, rule_set_subject
from recon.audit.events import append
from recon.db.models import RuleSetRecord


class DbRuleSetStore:
    def __init__(self, session: Session) -> None:
        self._session = session

    def insert_if_absent(
        self, rule_set_id: str, version: str, config_hash: str, resolved: Mapping[str, object]
    ) -> str:
        # Insert first, then read: two processes publishing at once both end up
        # comparing against whichever row won.
        inserted = self._session.execute(
            insert(RuleSetRecord)
            .values(
                id=rule_set_id, version=version, config_hash=config_hash, resolved=dict(resolved)
            )
            .on_conflict_do_nothing()
            .returning(RuleSetRecord.id)
        ).first()
        if inserted is not None:  # only the publish that stored the version records it
            append(
                self._session,
                ENGINE_ACTOR,
                ActorKind.ENGINE,
                Action.RULE_SET_PUBLISHED,
                rule_set_subject(rule_set_id, version),
                None,
                {"rule_set_id": rule_set_id, "version": version, "config_hash": config_hash},
            )
        return self._session.scalars(
            select(RuleSetRecord.config_hash).where(
                RuleSetRecord.id == rule_set_id, RuleSetRecord.version == version
            )
        ).one()
