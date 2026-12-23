"""A conversation branched from an answer of another conversation.

Revision ID: 0212
Revises: 0211
Create Date: 2026-12-23

Adds ``conversations.branched_from_conversation_id`` - a nullable UUID FK to
``conversations.id`` (ON DELETE SET NULL). Set on a conversation created by
"Branch" under an answer; read only for the sidebar breadcrumb "Branched from
<the source's current title>". SET NULL, so deleting the source never takes the
branch down with it and the breadcrumb simply disappears.

Reversible: downgrade drops the FK and the column.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0212"
down_revision = "0211"
branch_labels = None
depends_on = None

_COL = "branched_from_conversation_id"
_FK_NAME = "fk_conversations_branched_from_conversation_id"


def upgrade() -> None:
    op.add_column("conversations", sa.Column(_COL, UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        _FK_NAME, "conversations", "conversations", [_COL], ["id"], ondelete="SET NULL"
    )


def downgrade() -> None:
    op.drop_constraint(_FK_NAME, "conversations", type_="foreignkey")
    op.drop_column("conversations", _COL)
