"""Widen the built-in tool CHECK for the chat skill tools.

Revision ID: 0143
Revises: 0142
Create Date: 2026-10-20

Decision 2026-10-20: ``list_my_skills``, ``read_my_skill``,
``create_my_skill``, ``update_my_skill`` and ``delete_my_skill`` join the
``BuiltinTool`` registry. ``builtin_tool_settings.tool`` mirrors that enum
through ``ck_builtin_tool_settings_tool``; none of the five has settings, so
no row is written for them, but the CHECK stays the enum's mirror.

Also (decision 2026-10-21): a ``builtin`` attachment never stores
NULL ``tool_names`` any more (``backend/services/persona_servers.py``), so
existing NULL rows of the built-in server become the explicit list of the
tools that existed before the skill tools (the literal ``['download_file']``, not the
live registry, so none of the five new tools is granted). The downgrade
leaves them explicit.

Downgrade: restores the 0140 set. A persona that attaches one of the five by
name keeps its (now unresolvable) ``tool_names`` entry, so the downgrade
refuses while any ``persona_servers`` row, security-profile tool or skill
tool names one.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0143"
down_revision = "0142"
branch_labels = None
depends_on = None

_TOOL_CHECK = "ck_builtin_tool_settings_tool"
_OLD = ("download_file",)
_NEW = _OLD + (
    "list_my_skills",
    "read_my_skill",
    "create_my_skill",
    "update_my_skill",
    "delete_my_skill",
)


def _in(values: tuple[str, ...]) -> str:
    return "tool IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in(_NEW))
    op.execute(
        "UPDATE persona_servers SET tool_names = ARRAY['download_file']::text[] "
        "WHERE tool_names IS NULL AND mcp_server_id IN "
        "(SELECT id FROM mcp_servers WHERE kind = 'builtin')"
    )


def downgrade() -> None:
    new_only = _NEW[len(_OLD) :]
    bind = op.get_bind()
    named = bind.execute(
        sa.text(
            "SELECT (SELECT count(*) FROM persona_servers ps JOIN mcp_servers s "
            "ON s.id = ps.mcp_server_id WHERE s.kind = 'builtin' "
            "AND ps.tool_names && CAST(:names AS text[])) "
            "+ (SELECT count(*) FROM security_profile_tools p JOIN mcp_servers s "
            "ON s.id = p.mcp_server_id WHERE s.kind = 'builtin' "
            "AND p.mcp_tool = ANY(CAST(:names AS text[]))) "
            "+ (SELECT count(*) FROM skill_tools t JOIN mcp_servers s "
            "ON s.id = t.mcp_server_id WHERE s.kind = 'builtin' "
            "AND t.mcp_tool = ANY(CAST(:names AS text[])))"
        ),
        {"names": list(new_only)},
    ).scalar_one()
    if named:
        raise RuntimeError(
            f"Refusing to downgrade 0143: {named} persona attachment(s), security profile "
            "entr(ies) or skill tool declaration(s) name the chat skill tools. Remove them first."
        )
    op.drop_constraint(_TOOL_CHECK, "builtin_tool_settings", type_="check")
    op.create_check_constraint(_TOOL_CHECK, "builtin_tool_settings", _in(_OLD))
