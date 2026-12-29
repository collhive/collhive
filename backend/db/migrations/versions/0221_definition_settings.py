"""Definition settings: a workspace or a service declares values an admin sets in Studio.

Revision ID: 0221
Revises: 0220
Create Date: 2026-12-29

Decisions 2026-12-29: a definition declares ``settings`` (name, label, type, limits, default); an
admin sets them in Studio and every call gets them; a ``secret`` setting is write-only.

* ``settings`` JSONB NULL on ``execution_environments``, ``environment_builds``, ``services`` and
  ``service_revisions``: the declaration (the canonical JSON of
  ``backend/environments/definition_settings.py``; NULL: none), live on the workspace and the
  service's draft, frozen on a build and a revision. CHECK ``ck_<table>_settings``: NULL, or a list
  of 1 to 32 entries; the fields of each are the service layer's.
* ``definition_setting_values``: the value an admin set for an ordinary setting, one row per value
  (a missing row is the default), keyed by the workspace's or service's ``mcp_servers`` row and the
  setting's name, so one value serves every build and every version. CASCADE from the server.
* ``definition_setting_notices``: one row per setting whose value an update reset (the value no
  longer fits the new declaration), with the reason, so Studio flags it once on the card; removed
  when the admin dismisses it or sets the setting again. CASCADE from the server.
* ``environment_secrets``: a workspace's secret settings, the shape of ``service_secrets``
  (pgcrypto, write-only). CASCADE from the workspace.
* ``ck_audit_admin_actions_action_type`` gains ``environment_secret_set``,
  ``environment_secret_cleared``, ``definition_setting_changed`` and ``definition_setting_reset``:
  the allowed set is read from the constraint itself (as 0217 did) and the downgrade removes the
  values and leaves the constraint NOT VALID (the audit table is append-only).

The upgrade changes nothing for an existing install: no definition declares settings, so no image
hash or source hash changes. Downgrade refuses while a workspace or a service declares settings
(an admin can remove the declaration), and drops the values and the secrets with their tables.
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0221"
down_revision = "0220"
branch_labels = None
depends_on = None

_NAME = "^[A-Z][A-Z0-9_]{0,63}$"
_CHECK = (
    "settings IS NULL OR (jsonb_typeof(settings) = 'array' AND jsonb_array_length(settings) "
    "BETWEEN 1 AND 32)"
)
_TABLES = (
    ("execution_environments", "ck_execution_environments_settings"),
    ("environment_builds", "ck_environment_builds_settings"),
    ("services", "ck_services_settings"),
    ("service_revisions", "ck_service_revisions_settings"),
)

_ADMIN_TABLE = "audit_admin_actions"
_ADMIN_CK = "ck_audit_admin_actions_action_type"
_NEW_ACTIONS = (
    "environment_secret_set",
    "environment_secret_cleared",
    "definition_setting_changed",
    "definition_setting_reset",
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
    for table, constraint in _TABLES:
        op.add_column(table, sa.Column("settings", postgresql.JSONB(astext_type=sa.Text())))
        op.create_check_constraint(constraint, table, _CHECK)
    op.create_table(
        "definition_setting_values",
        sa.Column("mcp_server_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("value", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.ForeignKeyConstraint(["mcp_server_id"], ["mcp_servers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("mcp_server_id", "name"),
        sa.CheckConstraint(f"name ~ '{_NAME}'", name="ck_definition_setting_values_name"),
    )
    op.create_table(
        "definition_setting_notices",
        sa.Column("mcp_server_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["mcp_server_id"], ["mcp_servers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("mcp_server_id", "name"),
        sa.CheckConstraint(f"name ~ '{_NAME}'", name="ck_definition_setting_notices_name"),
    )
    op.create_table(
        "environment_secrets",
        sa.Column("environment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("value", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["environment_id"], ["execution_environments.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("environment_id", "name"),
        sa.CheckConstraint(f"name ~ '{_NAME}'", name="ck_environment_secrets_name"),
    )
    current = _allowed_actions()
    _set_actions(current + [v for v in _NEW_ACTIONS if v not in current])


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("execution_environments", "services"):
        if bind.execute(
            sa.text(f"SELECT 1 FROM {table} WHERE settings IS NOT NULL LIMIT 1")
        ).first():
            raise RuntimeError(
                "Cannot downgrade 0221 while a workspace or a service declares settings: remove "
                "the settings from those definitions first."
            )
    op.drop_table("environment_secrets")
    op.drop_table("definition_setting_notices")
    op.drop_table("definition_setting_values")
    for table, constraint in reversed(_TABLES):
        op.drop_constraint(constraint, table, type_="check")
        op.drop_column(table, "settings")
    _set_actions([v for v in _allowed_actions() if v not in _NEW_ACTIONS], not_valid=True)
