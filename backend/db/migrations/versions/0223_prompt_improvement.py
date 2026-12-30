"""Improve my prompt: a "Prompt improvement" model setting and its audit marker.

Revision ID: 0223
Revises: 0222
Create Date: 2026-12-30

Decision 2026-12-30: an employee (and an admin in the Studio Assistant) may ask a model to
improve the prompt they are writing, before sending it. Which models run it is one workspace
setting, in its own ordered list; there is no fallback to any other setting, and an empty list
means the feature is off everywhere.

* ``ck_system_model_entries_setting`` also accepts ``prompt_improvement`` (a sixth list in
  ``system_model_entries``).
* ``audit_tool_calls.prompt_improvement`` BOOLEAN NOT NULL DEFAULT false: true, in the same
  INSERT, on the row one improvement call writes (and the chat-policy guard call made for it).
  Such a row is nobody's turn or attempt: the readers of "the prompt's attempts" and the turn
  shaped audit statistics leave it out, the spend statistics keep it. A boolean rather than
  a message id because nothing is reviewed: the draft is stored nowhere. A constant default
  adds the column without rewriting the table.

Downgrade drops the column (the rows stay, unmarked) and deletes the new setting's list.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0223"
down_revision = "0222"
branch_labels = None
depends_on = None

_AUDIT = "audit_tool_calls"
_SETTING_CK = "ck_system_model_entries_setting"

# Frozen as literals (0172's set), never imported from ``SystemModelSetting``.
_SETTINGS_OLD = ("supervisor", "admin_agent", "title_generator", "guard", "summary")
_SETTINGS_NEW = _SETTINGS_OLD + ("prompt_improvement",)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.drop_constraint(_SETTING_CK, "system_model_entries", type_="check")
    op.create_check_constraint(
        _SETTING_CK, "system_model_entries", _in_expr("setting", _SETTINGS_NEW)
    )
    op.add_column(
        _AUDIT,
        sa.Column(
            "prompt_improvement",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column(_AUDIT, "prompt_improvement")
    op.execute("DELETE FROM system_model_entries WHERE setting = 'prompt_improvement'")
    op.drop_constraint(_SETTING_CK, "system_model_entries", type_="check")
    op.create_check_constraint(
        _SETTING_CK, "system_model_entries", _in_expr("setting", _SETTINGS_OLD)
    )
