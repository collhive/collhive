"""Answer check: a persona's Answer check model list.

Revision ID: 0221
Revises: 0220
Create Date: 2026-12-29

Decision 2026-12-29: an employee may ask for a one-click adversarial review of an assistant
answer (the answer check). Which models run it is a setting of the PERSONA that wrote the
answer, in its own ordered list; there is no workspace-wide setting and no fallback.

* ``persona_check_model_entries``: the persona's Answer check list, the same shape, keys and
  CHECKs as ``persona_model_entries`` (one entry per ``position``, exactly one of ``model_id`` /
  ``chain_id``; ``model_id`` and ``chain_id`` ``ON DELETE RESTRICT``, the persona's delete
  cascades). Unlike the persona's own list it may be empty: empty means the persona offers no
  check.

* ``message_answer_checks``: the check of one answer - one row per message, a claim
  (``running``) and then the verdict (``done``), its JSON sealed with the owner's key like the
  message text; cascades with the message.
* ``audit_tool_calls.answer_check_message_id`` UUID NULL (no FK: append-only): set in the same
  INSERT on the row an Answer check writes, so no reader ever sees the row without its marker.
  Readers of "the prompt's attempts" and the audit statistics leave such rows out.
* ``messages.copied_answer_status`` also accepts ``not_checkable`` (a branch copy of a reply the
  check never reviews).

Downgrade drops both tables (every persona's check list and every stored verdict go with them);
the rows an Answer check already wrote to ``audit_tool_calls`` stay, unmarked.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0221"
down_revision = "0220"
branch_labels = None
depends_on = None

_ENTRIES = "persona_check_model_entries"
_CHECKS = "message_answer_checks"
_AUDIT = "audit_tool_calls"
_COPIED_CHECK = "ck_messages_copied_answer_status"


def upgrade() -> None:
    op.create_table(
        _ENTRIES,
        sa.Column(
            "persona_id",
            UUID(as_uuid=True),
            sa.ForeignKey("personas.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column(
            "model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "chain_id",
            UUID(as_uuid=True),
            sa.ForeignKey("model_chains.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("persona_id", "position", name=f"{_ENTRIES}_pkey"),
        sa.CheckConstraint(
            "(model_id IS NULL) <> (chain_id IS NULL)", name=f"ck_{_ENTRIES}_one_target"
        ),
        sa.CheckConstraint("position >= 0", name=f"ck_{_ENTRIES}_position"),
        sa.UniqueConstraint("persona_id", "model_id", name=f"uq_{_ENTRIES}_model"),
        sa.UniqueConstraint("persona_id", "chain_id", name=f"uq_{_ENTRIES}_chain"),
    )
    op.create_index(f"ix_{_ENTRIES}_model_id", _ENTRIES, ["model_id"])
    op.create_index(f"ix_{_ENTRIES}_chain_id", _ENTRIES, ["chain_id"])

    op.create_table(
        _CHECKS,
        sa.Column(
            "message_id",
            UUID(as_uuid=True),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("claim_token", UUID(as_uuid=True), nullable=False),
        sa.Column(
            "claimed_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("result", sa.LargeBinary(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("audit_event_id", UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("status IN ('running', 'done')", name=f"ck_{_CHECKS}_status"),
        sa.CheckConstraint("(status = 'done') = (result IS NOT NULL)", name=f"ck_{_CHECKS}_result"),
    )
    op.create_index(f"ix_{_CHECKS}_user_id", _CHECKS, ["user_id"])
    op.add_column(_AUDIT, sa.Column("answer_check_message_id", UUID(as_uuid=True), nullable=True))
    op.drop_constraint(_COPIED_CHECK, "messages", type_="check")
    op.create_check_constraint(
        _COPIED_CHECK,
        "messages",
        "copied_answer_status IS NULL OR copied_answer_status IN "
        "('error', 'clarification', 'not_checkable')",
    )


def downgrade() -> None:
    op.execute(
        "UPDATE messages SET copied_answer_status = NULL WHERE copied_answer_status = 'not_checkable'"
    )
    op.drop_constraint(_COPIED_CHECK, "messages", type_="check")
    op.create_check_constraint(
        _COPIED_CHECK,
        "messages",
        "copied_answer_status IS NULL OR copied_answer_status IN ('error', 'clarification')",
    )
    op.drop_column(_AUDIT, "answer_check_message_id")
    op.drop_table(_CHECKS)
    op.drop_table(_ENTRIES)
