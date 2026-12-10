"""Tables, as in the data model section of docs/DESIGN.md.

Every amount is a signed ``bigint`` in minor units with an explicit currency.
There is no float or numeric amount column anywhere.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Dialect,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    Text,
    TypeDecorator,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from recon.agent.contract import ProposedAction
from recon.audit.actions import Action, ActorKind
from recon.breaks.detect import Severity
from recon.breaks.lifecycle import RESOLVED, BreakState
from recon.engine.model import CONFIDENCE_SCALE, Leg, RecordType, Role
from recon.money import format_amount, parse_amount
from recon.rules.schema import Cause

# Postgres' own default names, so the migration and the models agree.
NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "%(table_name)s_%(column_0_N_name)s_key",
    "ck": "%(table_name)s_%(constraint_name)s_check",
    "fk": "%(table_name)s_%(column_0_name)s_fkey",
    "pk": "%(table_name)s_pkey",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class SourceFile(Base):
    __tablename__ = "source_file"
    __table_args__ = (
        CheckConstraint(
            "source_type in ('ledger','gateway_txn','gateway_payout','bank')",
            name="source_type",
        ),
        UniqueConstraint("source_type", "sha256"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_type: Mapped[str] = mapped_column(Text)
    source_system: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(CHAR(64))
    filename: Mapped[str] = mapped_column(Text)
    byte_size: Mapped[int] = mapped_column(BigInteger)
    row_count: Mapped[int] = mapped_column(Integer)
    business_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(Text)  # parsed | partial | failed
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class QuarantinedRow(Base):
    __tablename__ = "quarantined_row"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("source_file.id"))
    line_no: Mapped[int] = mapped_column(Integer)
    raw: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)


class CanonicalRecord(Base):
    """The identity columns every canonical table shares."""

    __abstract__ = True

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, sort_order=-2)
    natural_key: Mapped[str] = mapped_column(Text, unique=True, sort_order=-1)
    raw: Mapped[dict[str, Any]] = mapped_column(JSONB, sort_order=100)
    first_file_id: Mapped[int] = mapped_column(ForeignKey("source_file.id"), sort_order=101)
    last_file_id: Mapped[int] = mapped_column(ForeignKey("source_file.id"), sort_order=102)
    revision: Mapped[int] = mapped_column(Integer, server_default="1", sort_order=103)


class LedgerEntry(CanonicalRecord):
    __tablename__ = "ledger_entry"
    __table_args__ = (
        Index(None, "gateway_ref"),
        Index(None, "amount_minor", "occurred_at"),
    )

    external_id: Mapped[str] = mapped_column(Text)
    order_ref: Mapped[str | None] = mapped_column(Text)
    gateway_ref: Mapped[str | None] = mapped_column(Text)
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(CHAR(3))
    booked_rate_bps: Mapped[int | None] = mapped_column(BigInteger)
    instrument: Mapped[str | None] = mapped_column(Text)
    scope: Mapped[str | None] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    occurred_tz: Mapped[str] = mapped_column(Text)


class GatewayTxn(CanonicalRecord):
    __tablename__ = "gateway_txn"
    __table_args__ = (
        Index(None, "payout_ref"),
        Index(None, "gross_minor", "captured_at"),
    )

    payment_id: Mapped[str] = mapped_column(Text)
    order_ref: Mapped[str | None] = mapped_column(Text)
    gross_minor: Mapped[int] = mapped_column(BigInteger)
    fee_minor: Mapped[int] = mapped_column(BigInteger)
    tax_minor: Mapped[int] = mapped_column(BigInteger)
    net_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(CHAR(3))
    settle_currency: Mapped[str] = mapped_column(CHAR(3))
    conv_rate_bps: Mapped[int | None] = mapped_column(BigInteger)
    instrument: Mapped[str | None] = mapped_column(Text)
    scope: Mapped[str | None] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    payout_ref: Mapped[str | None] = mapped_column(Text)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GatewayPayout(CanonicalRecord):
    __tablename__ = "gateway_payout"

    payout_ref: Mapped[str] = mapped_column(Text)
    gross_minor: Mapped[int] = mapped_column(BigInteger)
    fee_minor: Mapped[int] = mapped_column(BigInteger)
    tax_minor: Mapped[int] = mapped_column(BigInteger)
    adjustment_minor: Mapped[int] = mapped_column(BigInteger, server_default="0")
    net_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(CHAR(3))
    txn_count: Mapped[int | None] = mapped_column(Integer)
    initiated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expected_credit_date: Mapped[date | None] = mapped_column(Date)


class BankLine(CanonicalRecord):
    __tablename__ = "bank_line"
    __table_args__ = (
        Index(None, "utr"),
        Index(None, "amount_minor", "value_date"),
    )

    statement_ref: Mapped[str] = mapped_column(Text)
    utr: Mapped[str | None] = mapped_column(Text)
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(CHAR(3))
    narration: Mapped[str | None] = mapped_column(Text)
    value_date: Mapped[date] = mapped_column(Date)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RuleSetRecord(Base):
    """A published rule set version: immutable once stored."""

    __tablename__ = "rule_set"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[str] = mapped_column(Text, primary_key=True)
    config_hash: Mapped[str] = mapped_column(CHAR(64))
    resolved: Mapped[dict[str, Any]] = mapped_column(JSONB)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


CANONICAL_MODELS: dict[str, type[CanonicalRecord]] = {
    "ledger": LedgerEntry,
    "gateway_txn": GatewayTxn,
    "gateway_payout": GatewayPayout,
    "bank": BankLine,
}


# --- runs and matching ------------------------------------------------------------


def _one_of(column: str, values: list[str]) -> str:
    return f"{column} in ({', '.join(repr(v) for v in values)})"


class Permille(TypeDecorator[int]):
    """``numeric(4,3)`` in the database, whole thousandths in Python.

    Values cross as decimal text through ``recon.money``, so nothing here does
    arithmetic on a ``Decimal`` or a float.
    """

    impl = Numeric(4, 3)
    cache_ok = True

    def process_bind_param(self, value: int | None, dialect: Dialect) -> str | None:
        return None if value is None else format_amount(value, CONFIDENCE_SCALE)

    def process_result_value(self, value: object | None, dialect: Dialect) -> int | None:
        return None if value is None else parse_amount(str(value), CONFIDENCE_SCALE)


class ReconRun(Base):
    __tablename__ = "recon_run"
    __table_args__ = (
        ForeignKeyConstraint(
            ["rule_set_id", "rule_version"],
            ["rule_set.id", "rule_set.version"],
            name="recon_run_rule_set_id_fkey",
        ),
        CheckConstraint(_one_of("status", ["running", "complete", "failed"]), name="status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_key: Mapped[str] = mapped_column(CHAR(64), unique=True)
    business_date: Mapped[date] = mapped_column(Date)
    rule_set_id: Mapped[str] = mapped_column(Text)
    rule_version: Mapped[str] = mapped_column(Text)
    config_hash: Mapped[str] = mapped_column(CHAR(64))
    replay_of: Mapped[int | None] = mapped_column(ForeignKey("recon_run.id"))
    replay_reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    stats: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MatchGroupRow(Base):
    __tablename__ = "match_group"
    __table_args__ = (
        CheckConstraint(_one_of("leg", [leg.value for leg in Leg]), name="leg"),
        # The data model's three stages.
        CheckConstraint(_one_of("stage", ["exact", "tolerance", "grouping"]), name="stage"),
        CheckConstraint(_one_of("status", ["matched", "partial"]), name="status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(CHAR(64), unique=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("recon_run.id"))
    leg: Mapped[str] = mapped_column(Text)
    stage: Mapped[str] = mapped_column(Text)
    rule_version: Mapped[str] = mapped_column(Text)
    confidence_permille: Mapped[int] = mapped_column("confidence", Permille)
    residual_minor: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text)


class MatchMemberRow(Base):
    __tablename__ = "match_member"
    __table_args__ = (
        PrimaryKeyConstraint("group_id", "record_type", "record_id", "role"),
        Index(None, "natural_key"),
        CheckConstraint(_one_of("record_type", [t.value for t in RecordType]), name="record_type"),
        CheckConstraint(_one_of("role", [role.value for role in Role]), name="role"),
    )

    group_id: Mapped[int] = mapped_column(ForeignKey("match_group.id", ondelete="CASCADE"))
    record_type: Mapped[str] = mapped_column(Text)
    record_id: Mapped[int] = mapped_column(BigInteger)
    natural_key: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    allocated_minor: Mapped[int] = mapped_column(BigInteger)


# --- breaks ---------------------------------------------------------------------------

# A break is live until it is resolved. Only live breaks are unique by fingerprint: a
# resolved break is never reopened, so a subject that comes back gets a new break that
# supersedes the old one and shares its fingerprint.
LIVE = "state not in (" + ", ".join(repr(s.value) for s in sorted(RESOLVED)) + ")"


class BreakItem(Base):
    __tablename__ = "break_item"
    __table_args__ = (
        Index(None, "state", "cause"),
        Index(
            "uq_break_item_live_fingerprint",
            "fingerprint",
            unique=True,
            postgresql_where=text(LIVE),
        ),
        CheckConstraint(_one_of("cause", [c.value for c in Cause]), name="cause"),
        CheckConstraint(
            _one_of("classified_by", ["rules", "model", "human"]), name="classified_by"
        ),
        CheckConstraint(_one_of("severity", [s.value for s in Severity]), name="severity"),
        CheckConstraint(_one_of("state", [s.value for s in BreakState]), name="state"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(CHAR(64))
    cause: Mapped[str] = mapped_column(Text)
    classified_by: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(Text)
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(CHAR(3))
    state: Mapped[str] = mapped_column(Text)
    opened_run_id: Mapped[int] = mapped_column(ForeignKey("recon_run.id"))
    last_seen_run_id: Mapped[int] = mapped_column(ForeignKey("recon_run.id"))
    supersedes: Mapped[int | None] = mapped_column(ForeignKey("break_item.id"))
    assignee: Mapped[str | None] = mapped_column(Text)
    resolution_action: Mapped[str | None] = mapped_column(Text)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BreakEvidenceRow(Base):
    __tablename__ = "break_evidence"
    __table_args__ = (
        UniqueConstraint("break_id", "run_id", "kind"),
        Index(None, "break_id"),
        CheckConstraint(_one_of("kind", ["evidence", "classification"]), name="kind"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    break_id: Mapped[int] = mapped_column(ForeignKey("break_item.id"))
    run_id: Mapped[int] = mapped_column(ForeignKey("recon_run.id"))
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --- proposals and approvals -----------------------------------------------------------

# Where a proposal came from. A model's proposal exists only once its response passed
# every check in recon.agent.validate.
PROPOSAL_SOURCES = ["rules", "model"]
DECISIONS = ["approved", "rejected"]


class Proposal(Base):
    __tablename__ = "proposal"
    __table_args__ = (
        UniqueConstraint("break_id", "action", "action_params"),
        CheckConstraint(_one_of("action", [a.value for a in ProposedAction]), name="action"),
        CheckConstraint(_one_of("source", PROPOSAL_SOURCES), name="source"),
        CheckConstraint("response_hash ~ '^[0-9a-f]{64}$'", name="response_hash"),
        CheckConstraint(
            "source <> 'model' or (model is not null and prompt_version is not null"
            " and response_hash is not null)",
            name="model_provenance",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    break_id: Mapped[int] = mapped_column(ForeignKey("break_item.id"))
    action: Mapped[str] = mapped_column(Text)
    action_params: Mapped[dict[str, Any]] = mapped_column(JSONB)
    rationale: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str | None] = mapped_column(Text)
    response_hash: Mapped[str | None] = mapped_column(CHAR(64))
    validation: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Approval(Base):
    """A human's decision on a proposal. Nothing in the model layer writes one."""

    __tablename__ = "approval"
    __table_args__ = (
        UniqueConstraint("break_id", "proposal_id", "actor"),
        CheckConstraint(_one_of("decision", DECISIONS), name="decision"),
        CheckConstraint("state_hash ~ '^[0-9a-f]{64}$'", name="state_hash"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    break_id: Mapped[int] = mapped_column(ForeignKey("break_item.id"))
    proposal_id: Mapped[int] = mapped_column(ForeignKey("proposal.id"))
    actor: Mapped[str] = mapped_column(Text)
    decision: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    state_hash: Mapped[str] = mapped_column(CHAR(64))
    slack_channel: Mapped[str | None] = mapped_column(Text)
    slack_message_ts: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --- audit ----------------------------------------------------------------------------

SHA256_HEX = "~ '^[0-9a-f]{64}$'"


class AuditEvent(Base):
    """One link in the hash chain. Append-only: a trigger and the grants refuse any change.

    Write through recon.audit.events, never directly, so that the chain is
    extended under its lock and each row carries the right hashes.
    """

    __tablename__ = "audit_event"
    __table_args__ = (
        Index(None, "subject"),
        CheckConstraint(_one_of("actor_kind", [k.value for k in ActorKind]), name="actor_kind"),
        CheckConstraint(_one_of("action", [a.value for a in Action]), name="action"),
        CheckConstraint(f"prev_hash {SHA256_HEX}", name="prev_hash"),
        CheckConstraint(f"hash {SHA256_HEX}", name="hash"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="payload"),
    )

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    actor: Mapped[str] = mapped_column(Text)
    actor_kind: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("recon_run.id"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    prev_hash: Mapped[str] = mapped_column(CHAR(64))
    hash: Mapped[str] = mapped_column(CHAR(64))
