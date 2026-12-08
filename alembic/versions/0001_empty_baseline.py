"""empty baseline

Revision ID: 0001
Revises:
Create Date: 2026-12-08

Phase 0 creates no tables. This revision exists so later phases have a
committed base to build on.
"""

from collections.abc import Sequence

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
