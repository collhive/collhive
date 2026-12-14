"""Optional chat hard tool-call limit + an automation-step one.

Revision ID: 0147
Revises: 0146
Create Date: 2026-10-21

Decisions 2026-10-21 (maintainer):

- ``personas.tool_call_hard_limit`` becomes NULLABLE with no column default:
  NULL = off = truly unlimited (no ceiling at all). The settable range grows
  from 1..50 to 1..100. Every existing persona keeps its stored value; only a
  persona created from now on starts with it off.
- ``ck_personas_tool_call_soft_limit`` becomes ``soft IS NULL OR (soft >= 1
  AND soft <= 100 AND (hard IS NULL OR soft < hard))``: with the hard limit
  off the soft limit may be any 1..100, with one set it stays below it.
- New ``personas.automation_tool_call_hard_limit`` INT NULL (NULL = off =
  unlimited, CHECK 1..100), server default 50 for new personas: the hard limit
  of an automation AI step run as the persona (automations never use the chat
  limit). Every existing persona gets its current ``tool_call_hard_limit``
  copied into it, so automations behave exactly as before.
- New ``personas.tool_failure_retry_limit`` INT NOT NULL: how many
  failed tool calls in a row an answer tolerates before it stops (a success
  resets the count), CHECK 1..100, server default 10 — existing personas get
  10 too, from the same default on the ADD COLUMN.

Downgrade: drops the automation and failure-limit columns; an off chat hard limit becomes 10 (the
0129 default), a value above 50 is clamped to 50, and a soft limit that no
longer sits below the restored hard one is cleared; the NOT NULL, the default
and the 1..50 CHECK come back.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0147"
down_revision = "0146"
branch_labels = None
depends_on = None

# Frozen as literals (never imported from backend.constants): a migration
# states the schema as it was decided, whatever the constant later becomes.
_OLD_DEFAULT_HARD = 10
_OLD_HARD_MAX = 50
_NEW_HARD_MAX = 100
_AUTOMATION_DEFAULT = 50

_HARD_CK = "ck_personas_tool_call_hard_limit"
_SOFT_CK = "ck_personas_tool_call_soft_limit"
_AUTOMATION_CK = "ck_personas_automation_tool_call_hard_limit"
_FAILURE_CK = "ck_personas_tool_failure_retry_limit"
_FAILURE_DEFAULT = 10
_FAILURE_MAX = 100


def upgrade() -> None:
    op.drop_constraint(_SOFT_CK, "personas", type_="check")
    op.drop_constraint(_HARD_CK, "personas", type_="check")
    op.alter_column("personas", "tool_call_hard_limit", nullable=True, server_default=None)
    op.create_check_constraint(
        _HARD_CK,
        "personas",
        f"tool_call_hard_limit IS NULL OR tool_call_hard_limit BETWEEN 1 AND {_NEW_HARD_MAX}",
    )
    op.create_check_constraint(
        _SOFT_CK,
        "personas",
        "tool_call_soft_limit IS NULL OR (tool_call_soft_limit >= 1 AND "
        f"tool_call_soft_limit <= {_NEW_HARD_MAX} AND "
        "(tool_call_hard_limit IS NULL OR tool_call_soft_limit < tool_call_hard_limit))",
    )

    op.add_column(
        "personas",
        sa.Column(
            "automation_tool_call_hard_limit",
            sa.Integer(),
            nullable=True,
            server_default=sa.text(str(_AUTOMATION_DEFAULT)),
        ),
    )
    # Existing personas: automations keep exactly the limit they ran under.
    op.execute("UPDATE personas SET automation_tool_call_hard_limit = tool_call_hard_limit")
    op.create_check_constraint(
        _AUTOMATION_CK,
        "personas",
        "automation_tool_call_hard_limit IS NULL OR "
        f"automation_tool_call_hard_limit BETWEEN 1 AND {_NEW_HARD_MAX}",
    )

    op.add_column(
        "personas",
        sa.Column(
            "tool_failure_retry_limit",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_FAILURE_DEFAULT)),
        ),
    )
    op.create_check_constraint(
        _FAILURE_CK, "personas", f"tool_failure_retry_limit BETWEEN 1 AND {_FAILURE_MAX}"
    )


def downgrade() -> None:
    op.drop_constraint(_FAILURE_CK, "personas", type_="check")
    op.drop_column("personas", "tool_failure_retry_limit")
    op.drop_constraint(_AUTOMATION_CK, "personas", type_="check")
    op.drop_column("personas", "automation_tool_call_hard_limit")

    op.drop_constraint(_SOFT_CK, "personas", type_="check")
    op.drop_constraint(_HARD_CK, "personas", type_="check")
    op.execute(
        f"UPDATE personas SET tool_call_hard_limit = CASE "
        f"WHEN tool_call_hard_limit IS NULL THEN {_OLD_DEFAULT_HARD} "
        f"WHEN tool_call_hard_limit > {_OLD_HARD_MAX} THEN {_OLD_HARD_MAX} "
        f"ELSE tool_call_hard_limit END"
    )
    op.execute(
        "UPDATE personas SET tool_call_soft_limit = NULL "
        "WHERE tool_call_soft_limit >= tool_call_hard_limit"
    )
    op.alter_column(
        "personas",
        "tool_call_hard_limit",
        nullable=False,
        server_default=sa.text(str(_OLD_DEFAULT_HARD)),
    )
    op.create_check_constraint(
        _HARD_CK, "personas", f"tool_call_hard_limit BETWEEN 1 AND {_OLD_HARD_MAX}"
    )
    op.create_check_constraint(
        _SOFT_CK,
        "personas",
        "tool_call_soft_limit IS NULL OR "
        "(tool_call_soft_limit >= 1 AND tool_call_soft_limit < tool_call_hard_limit)",
    )
