"""break_item and break_evidence

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-09

A break is one unexplained amount, identified by a fingerprint over its cause and
subject records. ``fingerprint`` is unique only among *live* breaks (those not in
a resolved state), not outright as the data model first sketched: a resolved
break is never reopened, so when its subject reappears a new break is opened with
``supersedes`` pointing at the old one, and both carry the same fingerprint.

Evidence is appended per run and kind, never rewritten.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CAUSES = [
    "FEE", "FEE_TAX", "REFUND_PARTIAL", "CHARGEBACK", "TIMING_CUTOFF", "TIMING_BANK",
    "FX_RATE", "ROUNDING", "DUPLICATE", "BANK_CHARGE", "UNIDENTIFIED", "UNCLASSIFIED",
]  # fmt: skip
STATES = [
    "open", "triaged", "proposed", "awaiting_approval", "approved", "posted", "rejected",
    "auto_resolved", "escalated", "written_off",
]  # fmt: skip
RESOLVED = ["auto_resolved", "posted", "written_off"]


def one_of(column: str, values: list[str]) -> str:
    return f"{column} in ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "break_item",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("fingerprint", sa.CHAR(64), nullable=False),
        sa.Column("cause", sa.Text(), nullable=False),
        sa.Column("classified_by", sa.Text(), nullable=False),
        sa.Column("severity", sa.Text(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.CHAR(3), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("opened_run_id", sa.BigInteger(), nullable=False),
        sa.Column("last_seen_run_id", sa.BigInteger(), nullable=False),
        sa.Column("supersedes", sa.BigInteger(), nullable=True),
        sa.Column("assignee", sa.Text(), nullable=True),
        sa.Column("resolution_action", sa.Text(), nullable=True),
        sa.Column(
            "opened_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["opened_run_id"], ["recon_run.id"], name="break_item_opened_run_id_fkey"
        ),
        sa.ForeignKeyConstraint(
            ["last_seen_run_id"], ["recon_run.id"], name="break_item_last_seen_run_id_fkey"
        ),
        sa.ForeignKeyConstraint(
            ["supersedes"], ["break_item.id"], name="break_item_supersedes_fkey"
        ),
        sa.CheckConstraint(one_of("cause", CAUSES), name="cause"),
        sa.CheckConstraint(
            one_of("classified_by", ["rules", "model", "human"]), name="classified_by"
        ),
        sa.CheckConstraint(one_of("severity", ["low", "medium", "high"]), name="severity"),
        sa.CheckConstraint(one_of("state", STATES), name="state"),
    )
    op.create_index("ix_break_item_state_cause", "break_item", ["state", "cause"])
    op.create_index(
        "uq_break_item_live_fingerprint",
        "break_item",
        ["fingerprint"],
        unique=True,
        postgresql_where=sa.text(f"state not in ({', '.join(repr(s) for s in RESOLVED)})"),
    )

    op.create_table(
        "break_evidence",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("break_id", sa.BigInteger(), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["break_id"], ["break_item.id"], name="break_evidence_break_id_fkey"
        ),
        sa.ForeignKeyConstraint(["run_id"], ["recon_run.id"], name="break_evidence_run_id_fkey"),
        sa.UniqueConstraint(
            "break_id", "run_id", "kind", name="break_evidence_break_id_run_id_kind_key"
        ),
        sa.CheckConstraint(one_of("kind", ["evidence", "classification"]), name="kind"),
    )
    op.create_index("ix_break_evidence_break_id", "break_evidence", ["break_id"])


def downgrade() -> None:
    op.drop_table("break_evidence")
    op.drop_table("break_item")
