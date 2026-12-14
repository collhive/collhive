"""Automation runs as first-class conversations.

Revision ID: 0061
Revises: 0060
Create Date: 2026-07-14

Changes:
  1. Adds ``automations.conversation_id`` — nullable UUID FK -> conversations.id
     (ON DELETE SET NULL). Created on the automation's first run and reused on
     every subsequent run, so an automation gets ONE persistent conversation
     instead of a fresh throwaway conversation per run. ``SET NULL`` (not
     CASCADE) so that if the owner deletes the conversation, or the retention
     reaper reaps it, the automation survives and simply creates a new one on
     its next run.

  2. Adds ``messages.automation_run_id`` — nullable UUID, set on both messages
     of an automation run (the rendered prompt and the result). No FK: it is a
     per-run grouping token minted by the runner (``uuid4()``), not a foreign
     key to another table. Indexed for the "most recent run boundary" history
     query (``backend/conversations/persistence.py``).

  Existing per-run orphan conversations created before this migration are left
  as-is — NOT migrated/backfilled (explicit decision,
  "Decisions locked").

  Reversible: downgrade drops the index + both columns.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None

_AUTOMATIONS = "automations"
_MESSAGES = "messages"
_CONVERSATION_ID_COL = "conversation_id"
_AUTOMATION_RUN_ID_COL = "automation_run_id"
_FK_NAME = "fk_automations_conversation_id"
_INDEX_NAME = "ix_messages_automation_run_id"


def upgrade() -> None:
    # 1. automations.conversation_id
    op.add_column(
        _AUTOMATIONS,
        sa.Column(_CONVERSATION_ID_COL, UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _FK_NAME,
        _AUTOMATIONS,
        "conversations",
        [_CONVERSATION_ID_COL],
        ["id"],
        ondelete="SET NULL",
    )

    # 2. messages.automation_run_id (+ index)
    op.add_column(
        _MESSAGES,
        sa.Column(_AUTOMATION_RUN_ID_COL, UUID(as_uuid=True), nullable=True),
    )
    op.create_index(_INDEX_NAME, _MESSAGES, [_AUTOMATION_RUN_ID_COL])


def downgrade() -> None:
    op.drop_index(_INDEX_NAME, table_name=_MESSAGES)
    op.drop_column(_MESSAGES, _AUTOMATION_RUN_ID_COL)

    op.drop_constraint(_FK_NAME, _AUTOMATIONS, type_="foreignkey")
    op.drop_column(_AUTOMATIONS, _CONVERSATION_ID_COL)
