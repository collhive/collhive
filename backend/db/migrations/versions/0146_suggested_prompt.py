"""Next-prompt suggestion: messages.suggested_prompt + the built-in tool CHECK.

Revision ID: 0146
Revises: 0145
Create Date: 2026-10-21

Decision 2026-10-21: the ``suggest_next_prompt`` built-in tool.

* ``messages.suggested_prompt`` (BYTEA, nullable): the suggestion the answer's
  turn made, encrypted with the user's DEK like ``messages.content``. NULL for
  almost every message.
* ``ck_builtin_tool_settings_tool`` is widened to include the new tool (the
  enum's mirror; the tool has no settings, so no row is written for it).
* No ``persona_servers`` row is touched: a ``builtin`` attachment stores an
  explicit tool list (0143), so no existing persona is granted the new tool;
  as a belt, a stray NULL ``tool_names`` of the built-in server (which would
  follow the manifest and so grant it) becomes the explicit previous list.

Downgrade: drops the column (the stored suggestions go with it) and restores
the 0143 set. A persona attachment, security-profile entry or skill tool that
names ``suggest_next_prompt`` would keep an unresolvable entry, so the
downgrade refuses while any does.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0146"
down_revision = "0145"
branch_labels = None
depends_on = None

_TOOL_CHECK = "ck_builtin_tool_settings_tool"
_OLD = (
    "download_file",
    "list_my_skills",
    "read_my_skill",
    "create_my_skill",
    "update_my_skill",
    "delete_my_skill",
)
_NEW = _OLD + ("suggest_next_prompt",)


def _in(values: tuple[str, ...]) -> str:
    return "tool IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.add_column("messages", sa.Column("suggested_prompt", sa.LargeBinary(), nullable=True))
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in(_NEW))
    old_array = ", ".join(f"'{v}'" for v in _OLD)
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
            "AND 'suggest_next_prompt' = ANY(ps.tool_names)) "
            "+ (SELECT count(*) FROM security_profile_tools p JOIN mcp_servers s "
            "ON s.id = p.mcp_server_id WHERE s.kind = 'builtin' "
            "AND p.mcp_tool = 'suggest_next_prompt') "
            "+ (SELECT count(*) FROM skill_tools t JOIN mcp_servers s "
            "ON s.id = t.mcp_server_id WHERE s.kind = 'builtin' "
            "AND t.mcp_tool = 'suggest_next_prompt')"
        )
    ).scalar_one()
    if named:
        raise RuntimeError(
            f"Refusing to downgrade 0146: {named} persona attachment(s), security profile "
            "entr(ies) or skill tool declaration(s) name suggest_next_prompt. Remove them first."
        )
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in(_OLD))
    op.drop_column("messages", "suggested_prompt")
