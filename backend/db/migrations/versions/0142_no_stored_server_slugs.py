"""No stored slugs: drop mcp_servers.name; unique display names; audit server ids.

Revision ID: 0142
Revises: 0141
Create Date: 2026-10-20

Decision 2026-10-20 (the "no stored slugs" principle): a tool source
(``mcp_servers`` row of any kind) is identified by its id and labelled by its
display name. The second, stored "internal name" goes away.

Upgrade, in order:

1. Display names are trimmed, a blank one is set to the old ``name`` (so no row
   ends up unlabelled), then case-insensitive duplicate display names are renamed
   ``<name> (2)``, ``<name> (3)`` ... in ``created_at, id`` order (the oldest
   keeps its name). Every rename is printed.
2. ``ux_mcp_servers_display_name_lower``: unique index on
   ``lower(display_name)``.
3. ``audit_tool_calls`` and ``audit_tool_call_steps`` gain a nullable
   ``mcp_server_id`` (FK ``ON DELETE SET NULL``, indexed), and old rows are
   backfilled by matching their recorded ``mcp_server`` text to the still
   present ``mcp_servers.name`` (slugs were unique, so the match is exact).
   Rows whose text matches nothing (a deleted server, a consulted persona's
   name) keep ``mcp_server_id`` NULL and their recorded text. Neither table
   has an UPDATE-blocking trigger or rule (append-only is an application
   convention here; 0096 backfilled ``audit_oauth_events`` the same way), so
   this data step is a plain UPDATE; no history text is changed.
4. ``mcp_servers_name_key`` and the ``name`` column are dropped.

Downgrade: re-adds ``name`` NOT NULL UNIQUE with a slug generated from each
display name (``acme-crm``, ``acme-crm-2`` ...). The ORIGINAL slugs are NOT
restored and renamed duplicates keep their " (2)" names. The audit
``mcp_server_id`` columns and the display-name index are dropped; the
audit rows' recorded ``mcp_server`` text is left as it is.
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0142"
down_revision = "0141"
branch_labels = None
depends_on = None

_NAME_KEY = "mcp_servers_name_key"
_DISPLAY_INDEX = "ux_mcp_servers_display_name_lower"
_AUDIT_TABLES = ("audit_tool_calls", "audit_tool_call_steps")


def _fk(table: str) -> str:
    return f"fk_{table}_mcp_server_id"


def _ix(table: str) -> str:
    return f"ix_{table}_mcp_server_id"


def _dedupe_display_names(bind: sa.engine.Connection) -> list[tuple[str, str]]:
    """Rename case-insensitive duplicates; return ``[(old, new), ...]``.

    Every comparison key comes from SQL ``lower()`` (never Python's), so this
    agrees exactly with the ``lower(display_name)`` unique index below.
    """
    bind.execute(sa.text("UPDATE mcp_servers SET display_name = btrim(display_name)"))
    bind.execute(sa.text("UPDATE mcp_servers SET display_name = name WHERE display_name = ''"))
    rows = bind.execute(
        sa.text(
            "SELECT id, display_name, lower(display_name) AS k "
            "FROM mcp_servers ORDER BY created_at, id"
        )
    ).all()
    taken = {r.k for r in rows}
    seen: set[str] = set()
    renamed: list[tuple[str, str]] = []
    for row in rows:
        if row.k not in seen:
            seen.add(row.k)
            continue
        n = 2
        while True:
            candidate = f"{row.display_name} ({n})"
            key = bind.execute(sa.text("SELECT lower(:c)"), {"c": candidate}).scalar_one()
            if key not in taken:
                break
            n += 1
        taken.add(key)
        seen.add(key)
        bind.execute(
            sa.text("UPDATE mcp_servers SET display_name = :n WHERE id = :i"),
            {"n": candidate, "i": row.id},
        )
        renamed.append((row.display_name, candidate))
    return renamed


def upgrade() -> None:
    bind = op.get_bind()

    for old, new in _dedupe_display_names(bind):
        print(f"0142: tool source display name {old!r} was already taken; renamed to {new!r}")
    op.create_index(_DISPLAY_INDEX, "mcp_servers", [sa.text("lower(display_name)")], unique=True)

    for table in _AUDIT_TABLES:
        op.add_column(table, sa.Column("mcp_server_id", UUID(as_uuid=True), nullable=True))
        op.execute(
            f"UPDATE {table} a SET mcp_server_id = m.id "
            "FROM mcp_servers m WHERE a.mcp_server = m.name "
            # A consulted persona's row records the persona's name there.
            "AND a.mcp_tool IS DISTINCT FROM 'consult_persona'"
        )
        op.create_foreign_key(
            _fk(table), table, "mcp_servers", ["mcp_server_id"], ["id"], ondelete="SET NULL"
        )
        op.create_index(_ix(table), table, ["mcp_server_id"])

    op.drop_constraint(_NAME_KEY, "mcp_servers", type_="unique")
    op.drop_column("mcp_servers", "name")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "server"


def downgrade() -> None:
    bind = op.get_bind()
    op.add_column("mcp_servers", sa.Column("name", sa.Text(), nullable=True))
    rows = bind.execute(
        sa.text("SELECT id, display_name FROM mcp_servers ORDER BY created_at, id")
    ).all()
    used: set[str] = set()
    for row in rows:
        base = _slug(row.display_name)
        slug, n = base, 2
        while slug in used:
            slug = f"{base}-{n}"
            n += 1
        used.add(slug)
        bind.execute(
            sa.text("UPDATE mcp_servers SET name = :n WHERE id = :i"), {"n": slug, "i": row.id}
        )
    op.alter_column("mcp_servers", "name", nullable=False)
    op.create_unique_constraint(_NAME_KEY, "mcp_servers", ["name"])

    for table in _AUDIT_TABLES:
        op.drop_index(_ix(table), table_name=table)
        op.drop_constraint(_fk(table), table, type_="foreignkey")
        op.drop_column(table, "mcp_server_id")
    op.drop_index(_DISPLAY_INDEX, table_name="mcp_servers")
