"""match_group.leg accepts gateway_payout

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-09

The grouping stage explains each payout on a third leg, gateway transaction to
payout, so that a transaction's net allocated into payouts is counted apart
from its gross allocated against the ledger.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def one_of(column: str, values: list[str]) -> str:
    return f"{column} in ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.drop_constraint("match_group_leg_check", "match_group", type_="check")
    op.create_check_constraint(
        "match_group_leg_check",
        "match_group",
        one_of("leg", ["ledger_gateway", "payout_bank", "gateway_payout"]),
    )


def downgrade() -> None:
    op.execute("delete from match_group where leg = 'gateway_payout'")
    op.drop_constraint("match_group_leg_check", "match_group", type_="check")
    op.create_check_constraint(
        "match_group_leg_check", "match_group", one_of("leg", ["ledger_gateway", "payout_bank"])
    )
