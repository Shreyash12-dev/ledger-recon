"""ingest tables

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08

source_file, quarantined_row and the four canonical record tables.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def bigint(name: str, *, nullable: bool = False) -> sa.Column[int]:
    return sa.Column(name, sa.BigInteger(), nullable=nullable)


def text(name: str, *, nullable: bool = False) -> sa.Column[str]:
    return sa.Column(name, sa.Text(), nullable=nullable)


def currency(name: str) -> sa.Column[str]:
    return sa.Column(name, sa.CHAR(3), nullable=False)


def timestamptz(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def canonical_table(name: str, *columns: sa.Column[object]) -> None:
    """A canonical record table: its own columns between the shared identity columns."""
    op.create_table(
        name,
        sa.Column("id", sa.BigInteger(), primary_key=True),
        text("natural_key"),
        *columns,
        sa.Column("raw", postgresql.JSONB(), nullable=False),
        bigint("first_file_id"),
        bigint("last_file_id"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.UniqueConstraint("natural_key", name=f"{name}_natural_key_key"),
        sa.ForeignKeyConstraint(
            ["first_file_id"], ["source_file.id"], name=f"{name}_first_file_id_fkey"
        ),
        sa.ForeignKeyConstraint(
            ["last_file_id"], ["source_file.id"], name=f"{name}_last_file_id_fkey"
        ),
    )


def upgrade() -> None:
    op.create_table(
        "source_file",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        text("source_type"),
        text("source_system"),
        sa.Column("sha256", sa.CHAR(64), nullable=False),
        text("filename"),
        bigint("byte_size"),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("business_date", sa.Date(), nullable=False),
        text("status"),
        sa.Column(
            "ingested_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "source_type in ('ledger','gateway_txn','gateway_payout','bank')",
            name=op.f("source_file_source_type_check"),
        ),
        sa.UniqueConstraint("source_type", "sha256", name="source_file_source_type_sha256_key"),
    )
    op.create_table(
        "quarantined_row",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        bigint("file_id"),
        sa.Column("line_no", sa.Integer(), nullable=False),
        text("raw"),
        text("reason"),
        sa.ForeignKeyConstraint(
            ["file_id"], ["source_file.id"], name="quarantined_row_file_id_fkey"
        ),
    )

    canonical_table(
        "ledger_entry",
        text("external_id"),
        text("order_ref", nullable=True),
        text("gateway_ref", nullable=True),
        bigint("amount_minor"),
        currency("currency"),
        bigint("booked_rate_bps", nullable=True),
        text("instrument", nullable=True),
        text("scope", nullable=True),
        text("event_type"),
        timestamptz("occurred_at"),
        text("occurred_tz"),
    )
    op.create_index("ix_ledger_entry_gateway_ref", "ledger_entry", ["gateway_ref"])
    op.create_index(
        "ix_ledger_entry_amount_minor_occurred_at",
        "ledger_entry",
        ["amount_minor", "occurred_at"],
    )

    canonical_table(
        "gateway_txn",
        text("payment_id"),
        text("order_ref", nullable=True),
        bigint("gross_minor"),
        bigint("fee_minor"),
        bigint("tax_minor"),
        bigint("net_minor"),
        currency("currency"),
        currency("settle_currency"),
        bigint("conv_rate_bps", nullable=True),
        text("instrument", nullable=True),
        text("scope", nullable=True),
        text("event_type"),
        text("payout_ref", nullable=True),
        timestamptz("captured_at"),
        timestamptz("settled_at", nullable=True),
    )
    op.create_index("ix_gateway_txn_payout_ref", "gateway_txn", ["payout_ref"])
    op.create_index(
        "ix_gateway_txn_gross_minor_captured_at", "gateway_txn", ["gross_minor", "captured_at"]
    )

    canonical_table(
        "gateway_payout",
        text("payout_ref"),
        bigint("gross_minor"),
        bigint("fee_minor"),
        bigint("tax_minor"),
        sa.Column("adjustment_minor", sa.BigInteger(), nullable=False, server_default="0"),
        bigint("net_minor"),
        currency("currency"),
        sa.Column("txn_count", sa.Integer(), nullable=True),
        timestamptz("initiated_at"),
        sa.Column("expected_credit_date", sa.Date(), nullable=True),
    )

    canonical_table(
        "bank_line",
        text("statement_ref"),
        text("utr", nullable=True),
        bigint("amount_minor"),
        currency("currency"),
        text("narration", nullable=True),
        sa.Column("value_date", sa.Date(), nullable=False),
        timestamptz("posted_at", nullable=True),
    )
    op.create_index("ix_bank_line_utr", "bank_line", ["utr"])
    op.create_index(
        "ix_bank_line_amount_minor_value_date", "bank_line", ["amount_minor", "value_date"]
    )


def downgrade() -> None:
    for name in (
        "bank_line",
        "gateway_payout",
        "gateway_txn",
        "ledger_entry",
        "quarantined_row",
        "source_file",
    ):
        op.drop_table(name)
