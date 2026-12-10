"""proposal and approval

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-10

A proposal is a suggested resolution for a break: from the rules, or from the
model once its response has passed validation. It is a row in a queue, never a
command. An approval is a human's decision on one proposal, and only an
approval may ever lead to a journal entry; nothing in the model layer writes
one. ``journal_proposal`` comes with the approval loop that writes it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTIONS = [
    "auto_absorb", "post_fee_adjustment", "record_refund", "open_dispute_entry",
    "await_settlement", "post_fx_adjustment", "reverse_duplicate", "post_bank_charge",
    "manual_match", "investigate",
]  # fmt: skip
SHA256_HEX = "~ '^[0-9a-f]{64}$'"


def one_of(column: str, values: list[str]) -> str:
    return f"{column} in ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "proposal",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("break_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("action_params", postgresql.JSONB(), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column("response_hash", sa.CHAR(64), nullable=True),
        sa.Column("validation", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(["break_id"], ["break_item.id"], name="proposal_break_id_fkey"),
        sa.UniqueConstraint(
            "break_id", "action", "action_params", name="proposal_break_id_action_action_params_key"
        ),
        sa.CheckConstraint(one_of("action", ACTIONS), name="action"),
        sa.CheckConstraint(one_of("source", ["rules", "model"]), name="source"),
        sa.CheckConstraint(f"response_hash {SHA256_HEX}", name="response_hash"),
        # A model's proposal says which model, which prompt and which response.
        sa.CheckConstraint(
            "source <> 'model' or (model is not null and prompt_version is not null"
            " and response_hash is not null)",
            name="model_provenance",
        ),
    )

    op.create_table(
        "approval",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("break_id", sa.BigInteger(), nullable=False),
        sa.Column("proposal_id", sa.BigInteger(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("state_hash", sa.CHAR(64), nullable=False),
        sa.Column("slack_channel", sa.Text(), nullable=True),
        sa.Column("slack_message_ts", sa.Text(), nullable=True),
        sa.Column(
            "decided_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(["break_id"], ["break_item.id"], name="approval_break_id_fkey"),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], name="approval_proposal_id_fkey"),
        sa.UniqueConstraint(
            "break_id", "proposal_id", "actor", name="approval_break_id_proposal_id_actor_key"
        ),
        sa.CheckConstraint(one_of("decision", ["approved", "rejected"]), name="decision"),
        sa.CheckConstraint(f"state_hash {SHA256_HEX}", name="state_hash"),
    )


def downgrade() -> None:
    op.drop_table("approval")
    op.drop_table("proposal")
