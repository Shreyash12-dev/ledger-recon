"""Hand the classifier's residue to the model, and store what survives validation.

Only breaks the deterministic classifier left UNCLASSIFIED, still OPEN, are
considered. Every other break was settled by arithmetic and the model never
sees it. For each one:

1. its stored evidence and every field of the records it names are read;
2. the model is consulted outside any transaction (``recon.agent.consult``):
   at most two asks, each validated;
3. the outcome is written in one transaction, with its audit events:

   * accepted: a ``proposal`` row (source ``model``), the break moved OPEN,
     TRIAGED, PROPOSED, and its cause set to the model's if the model named
     one, with ``classified_by = model``. ``proposal_created`` records the
     model, prompt version, response hash and token counts;
   * rejected twice: the break stays UNCLASSIFIED and moves to ESCALATED, for
     a human. Each rejected answer is a ``proposal_rejected_by_validator``
     event and nothing else;
   * the provider could not answer: nothing is written and the break stays
     OPEN for the next attempt. An unanswered ask is not a strike.

Nothing here creates an approval, and nothing here can: the model's output is
a suggestion in a queue. Only a human decision turns a proposal into anything.

A break's fingerprint is never touched. It is the engine's identity for the
break (cause UNCLASSIFIED plus subjects), and a later run that finds the same
subjects must find this row, whatever the model said about it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from recon.agent.cache import ResponseCache
from recon.agent.config import Policy
from recon.agent.consult import Consultation, as_audit, consult
from recon.agent.payload import ModelInput, RecordView, model_input, record_view, referenced_keys
from recon.agent.providers import Provider, ProviderError
from recon.audit.actions import ENGINE_ACTOR, Action, ActorKind, break_subject
from recon.audit.events import NewEvent, append_many
from recon.breaks.detect import severity_for
from recon.breaks.lifecycle import BreakState
from recon.db.models import CANONICAL_MODELS, Base, BreakEvidenceRow, BreakItem, Proposal
from recon.rules.schema import Cause, RuleSet
from recon.run.breaks import CLASSIFIED_BY_RULES, move_break

CLASSIFIED_BY_MODEL = "model"
SOURCE_MODEL = "model"


class Result(StrEnum):
    PROPOSED = "proposed"
    ESCALATED = "escalated"
    UNAVAILABLE = "unavailable"  # the provider gave no answer; nothing was written
    SKIPPED = "skipped"  # someone else moved the break first


@dataclass(frozen=True)
class TriageOutcome:
    break_id: int
    fingerprint: str
    result: Result
    detail: str


def model_actor(model: str) -> str:
    return f"model:{model}"


def pending(engine: Engine) -> list[tuple[int, str]]:
    """The breaks the model may be asked about: (id, fingerprint), in fingerprint order."""
    with Session(engine) as session:
        rows = session.execute(
            select(BreakItem.id, BreakItem.fingerprint)
            .where(BreakItem.cause == Cause.UNCLASSIFIED.value)
            .where(BreakItem.classified_by == CLASSIFIED_BY_RULES)
            .where(BreakItem.state == BreakState.OPEN.value)
            .order_by(BreakItem.fingerprint)
        ).tuples()
        return list(rows.all())


def _latest(session: Session, break_id: int, kind: str) -> dict[str, Any]:
    payload: dict[str, Any] | None = session.scalars(
        select(BreakEvidenceRow.payload)
        .where(BreakEvidenceRow.break_id == break_id)
        .where(BreakEvidenceRow.kind == kind)
        .order_by(BreakEvidenceRow.run_id.desc())
        .limit(1)
    ).first()
    if payload is None:
        raise LookupError(f"break {break_id} has no {kind} stored")
    return payload


def _records(session: Session, keys: Sequence[str]) -> list[RecordView]:
    views: list[RecordView] = []
    for source_type, table in sorted(CANONICAL_MODELS.items()):
        rows = session.execute(
            select(table.natural_key, table.raw).where(table.natural_key.in_(keys))
        ).tuples()
        views.extend(record_view(key, source_type, raw) for key, raw in rows)
    return views


def load_input(engine: Engine, break_id: int, scales: Mapping[str, int]) -> ModelInput:
    """What the model is shown about ``break_id``: the stored evidence and its records."""
    with Session(engine) as session:
        row = session.get(BreakItem, break_id)
        if row is None:
            raise LookupError(f"no break {break_id}")
        evidence = _latest(session, break_id, "evidence")
        classification = _latest(session, break_id, "classification")
        records = _records(session, referenced_keys(evidence))
        return model_input(
            break_ref=break_subject(row.fingerprint),
            amount_minor=row.amount_minor,
            currency=row.currency,
            minor_unit_scale=scales[row.currency],
            evidence=evidence,
            classification=classification,
            records=records,
        )


def _rejections(break_id: int, fingerprint: str, consultation: Consultation) -> list[NewEvent]:
    return [
        NewEvent(
            model_actor(consultation.model),
            ActorKind.MODEL,
            Action.PROPOSAL_REJECTED_BY_VALIDATOR,
            break_subject(fingerprint),
            None,
            {
                "break_id": break_id,
                "model": consultation.model,
                "prompt_version": consultation.prompt_version,
                **as_audit(attempt),
            },
        )
        for attempt in consultation.attempts
        if not attempt.verdict.ok
    ]


def _still_open(session: Session, break_id: int) -> BreakItem | None:
    row = session.execute(
        select(BreakItem).where(BreakItem.id == break_id).with_for_update()
    ).scalar_one_or_none()
    if row is None or row.state != BreakState.OPEN.value:
        return None
    if row.cause != Cause.UNCLASSIFIED.value or row.classified_by != CLASSIFIED_BY_RULES:
        return None
    return row


def _store_proposal(
    session: Session, break_id: int, consultation: Consultation, params: dict[str, Any]
) -> int:
    """The proposal row's id.

    A break proposed for, rejected by a human and asked about again may get the
    same answer; that is the same proposal, not a second one.
    """
    response = consultation.accepted
    assert response is not None  # noqa: S101 -- only called with an accepted response
    final = consultation.final
    values = {
        "break_id": break_id,
        "action": response.proposed_action.value,
        "action_params": params,
        "rationale": response.explanation,
        "source": SOURCE_MODEL,
        "model": consultation.model,
        "prompt_version": consultation.prompt_version,
        "response_hash": final.response_sha256,
        "validation": {
            "checks_passed": [c.value for c in final.verdict.passed],
            "attempts": len(consultation.attempts),
            "cause": response.cause.value,
            "confidence_permille": response.confidence_permille,
            "evidence_refs": list(response.evidence_refs),
            "uncertain_about": response.uncertain_about,
        },
    }
    table = Base.metadata.tables[Proposal.__tablename__]
    inserted = session.execute(
        insert(table)
        .values(values)
        .on_conflict_do_nothing(index_elements=["break_id", "action", "action_params"])
        .returning(table.c.id)
    ).scalar_one_or_none()
    if inserted is not None:
        return int(inserted)
    return session.execute(
        select(Proposal.id)
        .where(Proposal.break_id == break_id)
        .where(Proposal.action == values["action"])
        .where(Proposal.action_params == params)
    ).scalar_one()


def _propose(
    session: Session, row: BreakItem, consultation: Consultation, rules: RuleSet
) -> TriageOutcome:
    response = consultation.accepted
    assert response is not None  # noqa: S101 -- only called with an accepted response
    final = consultation.final
    actor = model_actor(consultation.model)
    params = response.params().model_dump(mode="json")

    move_break(session, row.id, BreakState.TRIAGED, actor=actor, actor_kind=ActorKind.MODEL)
    cause_from = row.cause
    if response.cause is not Cause.UNCLASSIFIED:
        session.execute(
            update(BreakItem)
            .where(BreakItem.id == row.id)
            .values(
                cause=response.cause.value,
                classified_by=CLASSIFIED_BY_MODEL,
                severity=severity_for(response.cause, rules).value,
            )
        )
    proposal_id = _store_proposal(session, row.id, consultation, params)
    move_break(session, row.id, BreakState.PROPOSED, actor=actor, actor_kind=ActorKind.MODEL)
    append_many(
        session,
        [
            *_rejections(row.id, row.fingerprint, consultation),
            NewEvent(
                actor,
                ActorKind.MODEL,
                Action.PROPOSAL_CREATED,
                break_subject(row.fingerprint),
                None,
                {
                    "break_id": row.id,
                    "proposal_id": proposal_id,
                    "action": response.proposed_action.value,
                    "action_params": params,
                    "cause_from": cause_from,
                    "cause_to": response.cause.value,
                    "confidence_permille": response.confidence_permille,
                    "model": consultation.model,
                    "prompt_version": consultation.prompt_version,
                    **as_audit(final),
                },
            ),
        ],
    )
    return TriageOutcome(row.id, row.fingerprint, Result.PROPOSED, response.proposed_action.value)


def _escalate(session: Session, row: BreakItem, consultation: Consultation) -> TriageOutcome:
    append_many(session, _rejections(row.id, row.fingerprint, consultation))
    # Already UNCLASSIFIED; stated so that no model answer can have left another cause.
    session.execute(
        update(BreakItem).where(BreakItem.id == row.id).values(cause=Cause.UNCLASSIFIED.value)
    )
    move_break(
        session, row.id, BreakState.ESCALATED, actor=ENGINE_ACTOR, actor_kind=ActorKind.ENGINE
    )
    failure = consultation.final.verdict.failure
    detail = "" if failure is None else f"{failure.check.value}: {failure.reason}"
    return TriageOutcome(row.id, row.fingerprint, Result.ESCALATED, detail)


def record_consultation(
    engine: Engine, break_id: int, consultation: Consultation, rules: RuleSet
) -> TriageOutcome:
    """Write what the consultation decided, in one transaction, with its audit events."""
    with Session(engine) as session, session.begin():
        row = _still_open(session, break_id)
        if row is None:
            fingerprint = session.scalar(
                select(BreakItem.fingerprint).where(BreakItem.id == break_id)
            )
            return TriageOutcome(break_id, fingerprint or "", Result.SKIPPED, "no longer open")
        if consultation.accepted is not None:
            return _propose(session, row, consultation, rules)
        return _escalate(session, row, consultation)


def triage_break(  # noqa: PLR0913 -- the break, and everything the model layer needs
    engine: Engine,
    break_id: int,
    *,
    provider: Provider,
    cache: ResponseCache,
    policy: Policy,
    rules: RuleSet,
    scales: Mapping[str, int],
) -> TriageOutcome:
    """Consult the model about one break and record the outcome."""
    shown = load_input(engine, break_id, scales)
    try:
        consultation = consult(shown, provider, cache, policy)
    except ProviderError as exc:
        fingerprint = shown.break_ref.removeprefix("break:")
        return TriageOutcome(break_id, fingerprint, Result.UNAVAILABLE, str(exc))
    return record_consultation(engine, break_id, consultation, rules)


def triage(  # noqa: PLR0913 -- as triage_break
    engine: Engine,
    *,
    provider: Provider,
    cache: ResponseCache,
    policy: Policy,
    rules: RuleSet,
    scales: Mapping[str, int],
) -> list[TriageOutcome]:
    """Every pending break, in fingerprint order."""
    return [
        triage_break(
            engine,
            break_id,
            provider=provider,
            cache=cache,
            policy=policy,
            rules=rules,
            scales=scales,
        )
        for break_id, _ in pending(engine)
    ]
