"""Add automations.delivery_conversation_id.

Revision ID: 0070
Revises: 0069
Create Date: 2026-07-30

Decouples the monitoring thread (``automations.conversation_id`` — the
always-on run record: prompt + result + errors, regardless of delivery
method) from delivery (``delivery/chat`` steps post the result to a SEPARATE
user-facing conversation, per the delivery block's ``conversation_mode``
config: ``per_run`` creates a new conversation every delivery; ``single``
reuses one conversation across deliveries — that reused conversation is
this new column).

Mirrors migration 0061's ``automations.conversation_id`` addition exactly:
nullable UUID FK -> conversations.id, ON DELETE SET NULL (so deleting the
delivery conversation, or the retention reaper reaping it, does not take the
automation down with it — the runner just creates a fresh one on next
"single"-mode delivery, same as conversation_id's recreate-on-next-use
semantics in ``backend/automations/runner.py::_get_or_create_conversation``).

Reversible: downgrade drops the FK + column.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None

_AUTOMATIONS = "automations"
_COL = "delivery_conversation_id"
_FK_NAME = "fk_automations_delivery_conversation_id"


def upgrade() -> None:
    op.add_column(
        _AUTOMATIONS,
        sa.Column(_COL, UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _FK_NAME,
        _AUTOMATIONS,
        "conversations",
        [_COL],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(_FK_NAME, _AUTOMATIONS, type_="foreignkey")
    op.drop_column(_AUTOMATIONS, _COL)
