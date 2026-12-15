"""Hooks of a service version, and the durable jobs that call its ``forget_user`` hook.

Revision ID: 0206
Revises: 0205
Create Date: 2026-12-14

* ``service_revisions.hooks`` TEXT[] NOT NULL DEFAULT '{}': the hooks the version's source declares
  (today only ``forget_user``), found by the same list-mode run as its tools; the PUBLISHED
  version's value is what counts. Existing versions have none (the SDK had no hook before).
* ``service_forget_jobs``: one row per (service, deleted employee) whose ``forget_user`` hook
  is still to run. Written in the transaction that deletes the user; ``user_id`` is not a foreign
  key (the user's row is gone); ``service_id`` cascades with the service. ``attempts`` /
  ``next_attempt_at`` / ``last_error`` drive the retry with backoff.
* ``ck_audit_admin_actions_action_type`` gains ``service_user_data_forgotten`` (one row when a job
  finally succeeds): the allowed set is read from the constraint itself, as 0204 did, and the
  downgrade removes the value and leaves the constraint NOT VALID (the 0177 precedent).
* ``ck_audit_admin_actions_system_row`` (0176: a row has no admin only when it is an automatic
  publish) also admits that row type, and requires it to have no admin: the erasure is the
  system's own act, there is no administrator behind it (who deleted the employee is in the
  ``user_deleted`` row).
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, UUID

revision = "0206"
down_revision = "0205"
branch_labels = None
depends_on = None

_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"
_NEW = ("service_user_data_forgotten",)
_SYSTEM_ROW_CK = "ck_audit_admin_actions_system_row"
_OLD_SYSTEM_ROW = (
    "(admin_user_id IS NULL) = (action_type = 'service_published' "
    "AND COALESCE(confirmed_payload->>'automatic', '') = 'true')"
)
_NEW_SYSTEM_ROW = (
    "(admin_user_id IS NULL) = ((action_type = 'service_published' "
    "AND COALESCE(confirmed_payload->>'automatic', '') = 'true') "
    "OR action_type = 'service_user_data_forgotten')"
)


def _set_system_row(expression: str, *, not_valid: bool = False) -> None:
    op.execute(f'ALTER TABLE "{_ADMIN_TABLE}" DROP CONSTRAINT "{_SYSTEM_ROW_CK}"')
    op.execute(
        f'ALTER TABLE "{_ADMIN_TABLE}" ADD CONSTRAINT "{_SYSTEM_ROW_CK}" '
        f"CHECK ({expression}){' NOT VALID' if not_valid else ''}"
    )


def _allowed_actions() -> list[str]:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
                "JOIN pg_class t ON t.oid = c.conrelid "
                "WHERE c.conname = :n AND t.relname = :t"
            ),
            {"n": _ADMIN_CK, "t": _ADMIN_TABLE},
        )
        .scalar_one()
    )
    return re.findall(r"'([a-z0-9_]+)'", row)


def _set_actions(values: list[str], *, not_valid: bool = False) -> None:
    csv = ", ".join(f"'{v}'" for v in values)
    op.execute(f'ALTER TABLE "{_ADMIN_TABLE}" DROP CONSTRAINT "{_ADMIN_CK}"')
    op.execute(
        f'ALTER TABLE "{_ADMIN_TABLE}" ADD CONSTRAINT "{_ADMIN_CK}" '
        f"CHECK (action_type IN ({csv})){' NOT VALID' if not_valid else ''}"
    )


def upgrade() -> None:
    op.add_column(
        "service_revisions",
        sa.Column("hooks", ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'::text[]")),
    )
    op.create_table(
        "service_forget_jobs",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "service_id",
            UUID(as_uuid=True),
            sa.ForeignKey("services.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column(
            "next_attempt_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.UniqueConstraint("service_id", "user_id", name="uq_service_forget_jobs_service_user"),
    )
    op.create_index(
        "ix_service_forget_jobs_next_attempt_at", "service_forget_jobs", ["next_attempt_at"]
    )
    current = _allowed_actions()
    _set_actions(current + [v for v in _NEW if v not in current])
    _set_system_row(_NEW_SYSTEM_ROW)


def downgrade() -> None:
    _set_system_row(_OLD_SYSTEM_ROW, not_valid=True)
    _set_actions([v for v in _allowed_actions() if v not in _NEW], not_valid=True)
    op.drop_index("ix_service_forget_jobs_next_attempt_at", table_name="service_forget_jobs")
    op.drop_table("service_forget_jobs")
    op.drop_column("service_revisions", "hooks")
