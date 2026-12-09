"""audit_event, append-only, and the application role it is append-only for

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-10

Two separate locks on the log, because they fail in different ways:

* a trigger refuses UPDATE, DELETE and TRUNCATE for everyone, owner included,
  until a superuser deliberately switches triggers off;
* the application role is never granted UPDATE, DELETE or TRUNCATE on the table,
  and they are revoked explicitly besides, so the application is refused before
  any trigger runs, and it cannot switch the trigger off.

Until now the application connected as the login that owns the schema, which is
a superuser in development, and a superuser ignores grants. So this migration
also creates the application role, ``recon_app``, and grants it ordinary access
to every table, now and to come. The application switches to it on connect
(``recon.db.session.make_engine``).

Roles belong to the cluster, not the database, so the downgrade leaves the role
and its grants on the other tables alone: another database on the same server
may be using it. It removes only what is specific to the audit log.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "recon_app"
ACTOR_KINDS = ["human", "engine", "model"]
ACTIONS = [
    "file_ingested", "run_started", "run_completed", "run_failed", "group_matched",
    "break_opened", "break_evidence_added", "break_transitioned", "proposal_created",
    "proposal_rejected_by_validator", "approval_requested", "approval_granted",
    "approval_denied", "journal_proposed", "break_resolved", "rule_set_published",
]  # fmt: skip
SHA256_HEX = "~ '^[0-9a-f]{64}$'"


def one_of(column: str, values: list[str]) -> str:
    return f"{column} in ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.execute(
        f"""
        do $$
        begin
          if not exists (select from pg_roles where rolname = '{APP_ROLE}') then
            create role {APP_ROLE} nologin;
          end if;
        end
        $$
        """
    )
    op.execute(f"grant usage on schema public to {APP_ROLE}")
    op.execute(f"grant select, insert, update, delete on all tables in schema public to {APP_ROLE}")
    op.execute(f"grant usage, select on all sequences in schema public to {APP_ROLE}")
    op.execute(
        f"alter default privileges in schema public"
        f" grant select, insert, update, delete on tables to {APP_ROLE}"
    )
    op.execute(
        f"alter default privileges in schema public grant usage, select on sequences to {APP_ROLE}"
    )

    op.create_table(
        "audit_event",
        sa.Column("seq", sa.BigInteger(), primary_key=True),
        sa.Column(
            "occurred_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("actor_kind", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("prev_hash", sa.CHAR(64), nullable=False),
        sa.Column("hash", sa.CHAR(64), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["recon_run.id"], name="audit_event_run_id_fkey"),
        sa.CheckConstraint(one_of("actor_kind", ACTOR_KINDS), name="actor_kind"),
        sa.CheckConstraint(one_of("action", ACTIONS), name="action"),
        sa.CheckConstraint(f"prev_hash {SHA256_HEX}", name="prev_hash"),
        sa.CheckConstraint(f"hash {SHA256_HEX}", name="hash"),
        sa.CheckConstraint("jsonb_typeof(payload) = 'object'", name="payload"),
    )
    op.create_index("ix_audit_event_subject", "audit_event", ["subject"])

    op.execute(
        """
        create function audit_event_immutable() returns trigger as $$
        begin
          raise exception 'audit_event is append-only';
        end;
        $$ language plpgsql
        """
    )
    op.execute(
        """
        create trigger audit_event_no_change
          before update or delete on audit_event
          for each row execute function audit_event_immutable()
        """
    )
    # A row trigger does not see TRUNCATE, which would empty the log in one statement.
    op.execute(
        """
        create trigger audit_event_no_truncate
          before truncate on audit_event
          for each statement execute function audit_event_immutable()
        """
    )
    # The grants above gave the application role UPDATE and DELETE on every
    # table, this one included. Take them back here, explicitly.
    op.execute(f"revoke update, delete, truncate on audit_event from {APP_ROLE}")


def downgrade() -> None:
    op.drop_table("audit_event")  # its triggers go with it
    op.execute("drop function audit_event_immutable()")
