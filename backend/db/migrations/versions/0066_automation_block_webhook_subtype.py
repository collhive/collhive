"""Extend the automation_blocks kind/subtype CHECK to allow trigger/webhook.

Revision ID: 0066
Revises: 0065
Create Date: 2026-07-23

Changes:
  Replaces ``ck_automation_blocks_kind_subtype`` (migration 0065) with a
  version that additionally allows ``kind='trigger' AND subtype='webhook'``:

    kind='trigger'   -> subtype IN ('scheduled', 'webhook')
    kind='action'    -> subtype IN ('ai_step', 'delivery')
    kind='condition' -> (still no valid subtype)

Why: the "webhook trigger" authoring slice. This is ONLY the
admin-authoring surface — a ``trigger/webhook`` block declares the auth
METHOD (``config.auth_type`` in {token, hmac}, +``signature_header``/
``provider`` for hmac) via the application-layer validator in
``backend/api/admin/automation_blocks.py``. No inbound endpoint, no
per-automation secret minting, no signature verification, and no rate
limiting exist yet — those are the following runtime slice. See
``backend.db.constants.AUTOMATION_BLOCK_VALID_SUBTYPES`` /
``WebhookAuthType`` for the single source of truth.

Existing rows (trigger/scheduled, action/ai_step, action/delivery) all
still satisfy the widened CHECK.

Reversible: downgrade restores the exact 0065 CHECK text (works only if no
trigger/webhook row exists at downgrade time — none can, since this is the
same migration that introduces the ability to create one).
"""

from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None

_TABLE = "automation_blocks"
_CONSTRAINT = "ck_automation_blocks_kind_subtype"

_NEW_CHECK_EXPR = (
    "(kind = 'trigger' AND subtype IN ('scheduled', 'webhook')) "
    "OR (kind = 'action' AND subtype IN ('ai_step', 'delivery'))"
)
_OLD_CHECK_EXPR = (
    "(kind = 'trigger' AND subtype IN ('scheduled')) "
    "OR (kind = 'action' AND subtype IN ('ai_step', 'delivery'))"
)


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(_CONSTRAINT, _TABLE, _NEW_CHECK_EXPR)


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(_CONSTRAINT, _TABLE, _OLD_CHECK_EXPR)
