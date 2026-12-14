"""The chat automation built-in tools.

Revision ID: 0194
Revises: 0193
Create Date: 2026-11-23

Decisions 2026-11-23: ``list_my_automations``, ``read_my_automation``,
``create_my_automation``, ``update_my_automation`` and ``delete_my_automation`` let a
persona's run manage the caller's OWN scheduled automations on that persona.

* ``ck_builtin_tool_settings_tool`` gains the five names (the enum's mirror; the tools
  have no settings, so no row is written for them).
* No ``persona_servers`` row is touched: a ``builtin`` attachment stores an explicit tool
  list (0143), so no existing persona is granted the new tools; as a belt, a stray NULL
  ``tool_names`` of the built-in server (which would follow the manifest and so grant
  them) becomes the explicit earlier list.

Downgrade: restores the CHECK. It refuses while a persona attachment, security-profile
entry or skill tool names one of the five, which would keep an unresolvable entry.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0194"
down_revision = "0193"
branch_labels = None
depends_on = None

_TOOL_CHECK = "ck_builtin_tool_settings_tool"

# Frozen as literals (the set 0168 left), never imported from ``BuiltinTool``.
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
)
_ADDED = (
    "list_my_automations",
    "read_my_automation",
    "create_my_automation",
    "update_my_automation",
    "delete_my_automation",
)
_TOOLS_NEW = _TOOLS_OLD + _ADDED


def _in_expr(column: str, values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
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
    names = ", ".join(f"'{v}'" for v in _ADDED)
    named = bind.execute(
        sa.text(
            "SELECT (SELECT count(*) FROM persona_servers ps JOIN mcp_servers s "
            "ON s.id = ps.mcp_server_id WHERE s.kind = 'builtin' "
            f"AND ps.tool_names && ARRAY[{names}]::text[]) "
            "+ (SELECT count(*) FROM security_profile_tools p JOIN mcp_servers s "
            "ON s.id = p.mcp_server_id WHERE s.kind = 'builtin' "
            f"AND p.mcp_tool IN ({names})) "
            "+ (SELECT count(*) FROM skill_tools t JOIN mcp_servers s "
            "ON s.id = t.mcp_server_id WHERE s.kind = 'builtin' "
            f"AND t.mcp_tool IN ({names}))"
        )
    ).scalar_one()
    if named:
        raise RuntimeError(
            f"Refusing to downgrade 0194: {named} persona attachment(s), security profile "
            "entr(ies) or skill tool declaration(s) name a chat automation tool. "
            "Remove them first."
        )
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in_expr("tool", _TOOLS_OLD))
