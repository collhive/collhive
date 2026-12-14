"""Branch a single automation run into a new standalone conversation.

Revision ID: 0063
Revises: 0062
Create Date: 2026-07-18

Adds ``conversations.branched_from_automation_id`` — nullable UUID FK ->
automations.id (ON DELETE SET NULL). Set on a conversation created by
branching ONE run out of an automation's own conversation; used
only for a "branched from <automation display_name>" breadcrumb. SET NULL
(not CASCADE) so deleting the source automation doesn't take the branched
conversation down with it — a branched conversation is otherwise a fully
ordinary, independent conversation: no ``automation_id`` on it, no
``automation_run_id`` on any of its messages, normal last-20 history rule,
normal (non-read-only) user RBAC.

Reversible: downgrade drops the FK + column.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None

_CONVERSATIONS = "conversations"
_COL = "branched_from_automation_id"
_FK_NAME = "fk_conversations_branched_from_automation_id"


def upgrade() -> None:
    op.add_column(
        _CONVERSATIONS,
        sa.Column(_COL, UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _FK_NAME,
        _CONVERSATIONS,
        "automations",
        [_COL],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(_FK_NAME, _CONVERSATIONS, type_="foreignkey")
    op.drop_column(_CONVERSATIONS, _COL)
