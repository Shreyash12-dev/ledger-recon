"""recon_run, match_group and match_member

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08

A run of the matching cascade, the groups it made, and each group's members
with the amount of their record allocated to the group.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def one_of(column: str, values: list[str]) -> str:
    return f"{column} in ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "recon_run",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("run_key", sa.CHAR(64), nullable=False),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("rule_set_id", sa.Text(), nullable=False),
        sa.Column("rule_version", sa.Text(), nullable=False),
        sa.Column("config_hash", sa.CHAR(64), nullable=False),
        sa.Column("replay_of", sa.BigInteger(), nullable=True),
        sa.Column("replay_reason", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("stats", postgresql.JSONB(), nullable=True),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("run_key", name="recon_run_run_key_key"),
        sa.ForeignKeyConstraint(["replay_of"], ["recon_run.id"], name="recon_run_replay_of_fkey"),
        sa.ForeignKeyConstraint(
            ["rule_set_id", "rule_version"],
            ["rule_set.id", "rule_set.version"],
            name="recon_run_rule_set_id_fkey",
        ),
        sa.CheckConstraint(
            one_of("status", ["running", "complete", "failed"]), name="recon_run_status_check"
        ),
    )

    op.create_table(
        "match_group",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("fingerprint", sa.CHAR(64), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("leg", sa.Text(), nullable=False),
        sa.Column("stage", sa.Text(), nullable=False),
        sa.Column("rule_version", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Numeric(4, 3), nullable=False),
        sa.Column("residual_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.UniqueConstraint("fingerprint", name="match_group_fingerprint_key"),
        sa.ForeignKeyConstraint(["run_id"], ["recon_run.id"], name="match_group_run_id_fkey"),
        sa.CheckConstraint(
            one_of("leg", ["ledger_gateway", "payout_bank"]), name="match_group_leg_check"
        ),
        sa.CheckConstraint(
            one_of("stage", ["exact", "tolerance", "grouping"]), name="match_group_stage_check"
        ),
        sa.CheckConstraint(
            one_of("status", ["matched", "partial"]), name="match_group_status_check"
        ),
    )

    op.create_table(
        "match_member",
        sa.Column("group_id", sa.BigInteger(), nullable=False),
        sa.Column("record_type", sa.Text(), nullable=False),
        sa.Column("record_id", sa.BigInteger(), nullable=False),
        sa.Column("natural_key", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("allocated_minor", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint(
            "group_id", "record_type", "record_id", "role", name="match_member_pkey"
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["match_group.id"], name="match_member_group_id_fkey", ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            one_of("record_type", ["ledger", "gateway_txn", "payout", "bank"]),
            name="match_member_record_type_check",
        ),
        sa.CheckConstraint(
            one_of("role", ["principal", "fee", "tax", "adjustment"]),
            name="match_member_role_check",
        ),
    )
    op.create_index("ix_match_member_natural_key", "match_member", ["natural_key"])


def downgrade() -> None:
    op.drop_table("match_member")
    op.drop_table("match_group")
    op.drop_table("recon_run")
