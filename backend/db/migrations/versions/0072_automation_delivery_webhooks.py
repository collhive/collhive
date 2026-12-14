"""Add automation_delivery_webhooks table + delivery/webhook subtype
(outbound delivery webhook backend).

Revision ID: 0072
Revises: 0071
Create Date: 2026-08-01

Changes:
  1. Widens ``ck_automation_blocks_kind_subtype`` (migration 0069's version)
     to additionally admit ``(delivery, webhook)`` — the outbound delivery
     method, sibling to the already-valid ``(trigger, webhook)`` inbound
     pair (``webhook`` is the bidirectional connector
     sign-off). ``(delivery, chat)`` stays valid, unchanged.

  2. Creates ``automation_delivery_webhooks`` — a sibling 1:1 to
     ``automations`` (mirrors ``automation_trigger_webhooks``, FLIPPED for
     outbound — see ``AutomationDeliveryWebhook``'s docstring for why this is a
     separate table rather than a unified webhook table with a
     ``direction`` column, and ``AutomationDeliveryWebhook``'s docstring
     for the full rationale):
       automation_id      UUID FK -> automations.id, UNIQUE, ON DELETE CASCADE.
       target_url         TEXT NOT NULL — user-supplied HTTPS destination
                           (validated by
                           backend.automations.delivery_webhook.validate_delivery_url
                           at create AND again immediately before every
                           send — this migration does not enforce URL
                           shape at the DB layer, same as the inbound
                           table not enforcing webhook_id shape).
       auth_type           TEXT NOT NULL, CHECK IN ('token', 'hmac').
       encrypted_secret    BYTEA NOT NULL — pgcrypto ciphertext of the
                           CollHive-GENERATED signing secret. Unlike the inbound
                           token mode's one-way ``secret_hash``, this is
                           ALWAYS reversibly encrypted (never NULL, for
                           EITHER auth_type) because CollHive must send/sign
                           with it on every outbound POST, not just verify
                           it once.
       signature_header    TEXT NULL — required (non-NULL) for hmac,
                           snapshotted from the owning block's declared
                           ``config.signature_header`` at mint time; NULL
                           for token. Enforced by the shape CHECK below.
       created_at          TIMESTAMPTZ.

     Shape CHECK (``ck_automation_delivery_webhooks_auth_shape``):
       token -> signature_header IS NULL
       hmac  -> signature_header IS NOT NULL

This is ONLY the storage + taxonomy layer; admin authoring validation
(``backend/api/admin/automation_blocks.py::_validate_webhook_delivery_config``),
mint-on-compose (``backend/api/automations.py::create_automation``), and the
runner's signed outbound POST (``backend/automations/delivery_webhook.py`` +
``backend/automations/runner.py``) are application-layer, landing in the same
change. See ARCHITECTURE.md "Automations" for the full outbound-webhook
design.

Reversible: downgrade drops the new table's constraints + the table itself,
then narrows the pair CHECK back to its pre-0072 text (clean only if no
``(delivery, webhook)`` block rows exist at downgrade time — same documented
precedent as migrations 0067/0068's narrowing downgrades).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None

_BLOCKS = "automation_blocks"
_KIND_SUBTYPE_CHECK = "ck_automation_blocks_kind_subtype"

_TABLE = "automation_delivery_webhooks"
_AUTH_TYPE_CHECK = "ck_automation_delivery_webhooks_auth_type"
_SHAPE_CHECK = "ck_automation_delivery_webhooks_auth_shape"

_OLD_KIND_SUBTYPE_EXPR = (
    "(kind = 'trigger' AND subtype IN ('scheduled', 'webhook')) "
    "OR (kind = 'action' AND subtype IN ('ai_step')) "
    "OR (kind = 'delivery' AND subtype IN ('chat'))"
)
_NEW_KIND_SUBTYPE_EXPR = (
    "(kind = 'trigger' AND subtype IN ('scheduled', 'webhook')) "
    "OR (kind = 'action' AND subtype IN ('ai_step')) "
    "OR (kind = 'delivery' AND subtype IN ('chat', 'webhook'))"
)


def upgrade() -> None:
    # 1. Widen the (kind, subtype) pair CHECK to admit (delivery, webhook).
    op.drop_constraint(_KIND_SUBTYPE_CHECK, _BLOCKS, type_="check")
    op.create_check_constraint(_KIND_SUBTYPE_CHECK, _BLOCKS, _NEW_KIND_SUBTYPE_EXPR)

    # 2. New automation_delivery_webhooks table.
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "automation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automations.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("target_url", sa.Text(), nullable=False),
        sa.Column("auth_type", sa.Text(), nullable=False, server_default="token"),
        sa.Column("encrypted_secret", sa.LargeBinary(), nullable=False),
        sa.Column("signature_header", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_check_constraint(_AUTH_TYPE_CHECK, _TABLE, "auth_type IN ('token', 'hmac')")
    op.create_check_constraint(
        _SHAPE_CHECK,
        _TABLE,
        "(auth_type = 'token' AND signature_header IS NULL) "
        "OR (auth_type = 'hmac' AND signature_header IS NOT NULL)",
    )


def downgrade() -> None:
    # Reverse order.
    op.drop_constraint(_SHAPE_CHECK, _TABLE, type_="check")
    op.drop_constraint(_AUTH_TYPE_CHECK, _TABLE, type_="check")
    op.drop_table(_TABLE)

    # Narrowing the pair CHECK back is only clean if no (delivery, webhook)
    # block rows exist at downgrade time (documented precedent — see
    # migrations 0067/0068's narrowing downgrades).
    op.drop_constraint(_KIND_SUBTYPE_CHECK, _BLOCKS, type_="check")
    op.create_check_constraint(_KIND_SUBTYPE_CHECK, _BLOCKS, _OLD_KIND_SUBTYPE_EXPR)
