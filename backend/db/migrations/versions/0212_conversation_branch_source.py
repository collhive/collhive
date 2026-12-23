"""A conversation branched from an answer of another conversation.

Revision ID: 0212
Revises: 0211
Create Date: 2026-12-23

Adds ``conversations.branched_from_conversation_id`` - a nullable UUID FK to
``conversations.id`` (ON DELETE SET NULL). Set on a conversation created by
"Branch" under an answer; read only for the sidebar breadcrumb "Branched from
<the source's current title>". SET NULL, so deleting the source never takes the
branch down with it and the breadcrumb simply disappears.

Also adds ``messages.copied_answer_status`` (``error`` | ``clarification`` | NULL):
the answer state a branch keeps on a copied reply, because the live markers come
from the audit row, which a copy never carries. Set only by the branch copy.

``messages.copied_persona_id`` (UUID FK ``personas`` ON DELETE SET NULL) likewise keeps
the persona that wrote a copied answer, so the thread draws its badge without the
trace rows a copy never carries; a partial index keeps persona deletes from scanning
``messages``.

A partial index on the new column keeps conversation deletes (which SET NULL the
self-FK) from scanning ``conversations``.

Reversible: downgrade drops the index, FK and columns.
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
_INDEX = "ix_conversations_branched_from_conversation_id"
_STATUS_CHECK = "ck_messages_copied_answer_status"
_PERSONA_FK = "fk_messages_copied_persona_id"
_PERSONA_INDEX = "ix_messages_copied_persona_id"


def upgrade() -> None:
    op.add_column("conversations", sa.Column(_COL, UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        _FK_NAME, "conversations", "conversations", [_COL], ["id"], ondelete="SET NULL"
    )
    op.create_index(
        _INDEX,
        "conversations",
        [_COL],
        postgresql_where=sa.text(f"{_COL} IS NOT NULL"),
    )
    op.add_column("messages", sa.Column("copied_answer_status", sa.Text(), nullable=True))
    op.create_check_constraint(
        _STATUS_CHECK,
        "messages",
        "copied_answer_status IS NULL OR copied_answer_status IN ('error', 'clarification')",
    )
    op.add_column("messages", sa.Column("copied_persona_id", UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        _PERSONA_FK, "messages", "personas", ["copied_persona_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index(
        _PERSONA_INDEX,
        "messages",
        ["copied_persona_id"],
        postgresql_where=sa.text("copied_persona_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(_PERSONA_INDEX, table_name="messages")
    op.drop_constraint(_PERSONA_FK, "messages", type_="foreignkey")
    op.drop_column("messages", "copied_persona_id")
    op.drop_constraint(_STATUS_CHECK, "messages", type_="check")
    op.drop_column("messages", "copied_answer_status")
    op.drop_index(_INDEX, table_name="conversations")
    op.drop_constraint(_FK_NAME, "conversations", type_="foreignkey")
    op.drop_column("conversations", _COL)
