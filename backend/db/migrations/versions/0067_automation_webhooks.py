"""Add automation_webhooks table + AutomationTrigger.WEBHOOK (runtime slice).

Revision ID: 0067
Revises: 0066
Create Date: 2026-07-23

Changes:
  1. Creates the ``automation_webhooks`` table — a sibling 1:1 to
     ``automations`` (mirrors the ``local_mcp_servers`` sidecar shape),
     created only when an automation is composed from a ``trigger/webhook``
     block:
       webhook_id     TEXT UNIQUE NOT NULL, indexed — the OPAQUE,
                       unguessable URL locator (``secrets.token_urlsafe``,
                       NOT the automation UUID — non-enumerable).
       automation_id  UUID FK -> automations.id, UNIQUE, ON DELETE CASCADE.
       secret_hash    TEXT NOT NULL — sha256 hex of the caller's secret. The
                       plaintext secret is NEVER stored.
       auth_type      TEXT NOT NULL, CHECK = 'token' (only method built in
                       this change; widened by a future migration alongside
                       HMAC's ``encrypted_secret`` column).
       created_at     TIMESTAMPTZ.

  2. Extends ``ck_audit_tool_calls_automation_trigger`` (migration 0062) to
     additionally allow ``'webhook'`` (mirrors AutomationTrigger.WEBHOOK in
     backend/db/constants.py) — a webhook-triggered run tags its audit row
     the same way a scheduled/manual run does.

This is ONLY the runtime security core (storage + trigger tag); the inbound
endpoint, secret minting on compose, and rate limiting are application-layer
(backend/automations/webhooks.py, backend/api/automation_webhooks.py,
backend/api/automations.py). See ARCHITECTURE.md "Automations" for the full
webhook-runtime design.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None

_TRIGGER_TABLE = "audit_tool_calls"
_TRIGGER_COLUMN = "automation_trigger"
_TRIGGER_CHECK = "ck_audit_tool_calls_automation_trigger"
_OLD_TRIGGER_VALUES = ("scheduled", "manual")
_NEW_TRIGGER_VALUES = ("scheduled", "manual", "webhook")


def upgrade() -> None:
    # 1. automation_webhooks sidecar table.
    op.create_table(
        "automation_webhooks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("webhook_id", sa.Text(), nullable=False),
        sa.Column(
            "automation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automations.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("secret_hash", sa.Text(), nullable=False),
        sa.Column("auth_type", sa.Text(), nullable=False, server_default="token"),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_unique_constraint(
        "uq_automation_webhooks_webhook_id", "automation_webhooks", ["webhook_id"]
    )
    op.create_index("ix_automation_webhooks_webhook_id", "automation_webhooks", ["webhook_id"])
    op.create_check_constraint(
        "ck_automation_webhooks_auth_type",
        "automation_webhooks",
        "auth_type = 'token'",
    )

    # 2. Extend the audit_tool_calls.automation_trigger CHECK with 'webhook'.
    op.drop_constraint(_TRIGGER_CHECK, _TRIGGER_TABLE, type_="check")
    new_values = ", ".join(f"'{v}'" for v in _NEW_TRIGGER_VALUES)
    op.create_check_constraint(
        _TRIGGER_CHECK,
        _TRIGGER_TABLE,
        f"{_TRIGGER_COLUMN} IS NULL OR {_TRIGGER_COLUMN} IN ({new_values})",
    )


def downgrade() -> None:
    # 2. Restore the old automation_trigger CHECK (works only if no 'webhook'
    #    row exists at downgrade time).
    op.drop_constraint(_TRIGGER_CHECK, _TRIGGER_TABLE, type_="check")
    old_values = ", ".join(f"'{v}'" for v in _OLD_TRIGGER_VALUES)
    op.create_check_constraint(
        _TRIGGER_CHECK,
        _TRIGGER_TABLE,
        f"{_TRIGGER_COLUMN} IS NULL OR {_TRIGGER_COLUMN} IN ({old_values})",
    )

    # 1. Drop automation_webhooks.
    op.drop_table("automation_webhooks")
