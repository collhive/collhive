"""The ``suggest_save_as`` built-in tool and the stored chip.

Revision ID: 0196
Revises: 0195
Create Date: 2026-11-24

Decisions 2026-11-23: the model offers a chip under its answer, "Save as a
skill" / "Automate this", that sends a message asking the assistant to save what just
happened.

* ``messages.save_as_suggestion`` (BYTEA, nullable): the chip's ``{kind, request}`` as
  JSON, encrypted with the owner's key like ``messages.content``. NULL for almost every
  message, and again once the employee dismissed it.
* ``ck_builtin_tool_settings_tool`` gains ``suggest_save_as`` (the enum's mirror; the tool
  has no settings, so no row is written for it).
* No ``persona_servers`` row is touched: a ``builtin`` attachment stores an explicit tool
  list (0143), so no existing persona is granted the new tool; as a belt, a stray NULL
  ``tool_names`` of the built-in server (which would follow the manifest and so grant it)
  becomes the explicit earlier list.

Downgrade: drops the column (stored chips go with it) and restores the CHECK. It refuses
while a persona attachment, security-profile entry or skill tool names the tool.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0196"
down_revision = "0195"
branch_labels = None
depends_on = None

_TOOL_CHECK = "ck_builtin_tool_settings_tool"

# Frozen as literals (the set 0194 left), never imported from ``BuiltinTool``.
_TOOLS_OLD = (
    "download_file",
    "list_my_skills",
    "read_my_skill",
    "create_my_skill",
    "update_my_skill",
    "delete_my_skill",
    "suggest_next_prompt",
    "save_helper",
    "delete_helper",
    "ask_user",
    "list_my_automations",
    "read_my_automation",
    "create_my_automation",
    "update_my_automation",
    "delete_my_automation",
)
_ADDED = "suggest_save_as"
_TOOLS_NEW = _TOOLS_OLD + (_ADDED,)


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    op.add_column("messages", sa.Column("save_as_suggestion", sa.LargeBinary(), nullable=True))
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in_expr("tool", _TOOLS_NEW))
    old_array = ", ".join(f"'{v}'" for v in _TOOLS_OLD)
    op.execute(
        f"UPDATE persona_servers SET tool_names = ARRAY[{old_array}]::text[] "
        "WHERE tool_names IS NULL AND mcp_server_id IN "
        "(SELECT id FROM mcp_servers WHERE kind = 'builtin')"
    )


def downgrade() -> None:
    bind = op.get_bind()
    named = bind.execute(
        sa.text(
            "SELECT (SELECT count(*) FROM persona_servers ps JOIN mcp_servers s "
            "ON s.id = ps.mcp_server_id WHERE s.kind = 'builtin' "
            f"AND '{_ADDED}' = ANY(ps.tool_names)) "
            "+ (SELECT count(*) FROM security_profile_tools p JOIN mcp_servers s "
            "ON s.id = p.mcp_server_id WHERE s.kind = 'builtin' "
            f"AND p.mcp_tool = '{_ADDED}') "
            "+ (SELECT count(*) FROM skill_tools t JOIN mcp_servers s "
            "ON s.id = t.mcp_server_id WHERE s.kind = 'builtin' "
            f"AND t.mcp_tool = '{_ADDED}')"
        )
    ).scalar_one()
    if named:
        raise RuntimeError(
            f"Refusing to downgrade 0196: {named} persona attachment(s), security profile "
            "entr(ies) or skill tool declaration(s) name suggest_save_as. Remove them first."
        )
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in_expr("tool", _TOOLS_OLD))
    op.drop_column("messages", "save_as_suggestion")
