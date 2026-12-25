"""Live view settings: which tools of a service or an environment stream, and the limits.

Revision ID: 0214
Revises: 0213
Create Date: 2026-12-25

A tool call may show the employee what it is doing while it runs (JPEG frames and status lines).
This migration is the settings layer only; nothing here streams yet.

Services:
- ``service_tool_settings.live_view`` BOOLEAN NULL: the admin's live switch for one tool (NULL =
  follow the definition's ``stream.tools``, else off), kept by tool name across versions.
- ``services.stream`` / ``service_revisions.stream`` JSONB NULL: the definition's ``{tools, kinds}``
  - the DRAFT's and the one frozen on a revision when it is queued (it rides with the version, like
  the daemons; the build check reads the revision's).
- ``services.stream_max_fps`` / ``stream_max_frame_bytes`` (live limits, CHECKed) and
  ``stream_daemon_safe`` (the statement that no daemon produces what is streamed).

Environments:
- ``environment_tools.live_view`` BOOLEAN NOT NULL default false.
- ``execution_environments.stream_max_fps`` / ``stream_max_frame_bytes``.

Bounds and defaults are frozen as literals, never imported from application code. Reversible: the
downgrade refuses while a live view is switched on or a version declares ``stream``.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0214"
down_revision = "0213"
branch_labels = None
depends_on = None

_FPS_MIN, _FPS_MAX, _FPS_DEFAULT = 1, 30, 10
_BYTES_MIN, _BYTES_MAX, _BYTES_DEFAULT = 16384, 2097152, 524288
_LIMIT_TABLES = ("services", "execution_environments")


def upgrade() -> None:
    op.add_column("service_tool_settings", sa.Column("live_view", sa.Boolean(), nullable=True))
    op.add_column("services", sa.Column("stream", JSONB(none_as_null=True), nullable=True))
    op.add_column("service_revisions", sa.Column("stream", JSONB(none_as_null=True), nullable=True))
    op.add_column(
        "services",
        sa.Column("stream_daemon_safe", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "environment_tools",
        sa.Column("live_view", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    for table in _LIMIT_TABLES:
        op.add_column(
            table,
            sa.Column(
                "stream_max_fps",
                sa.SmallInteger(),
                nullable=False,
                server_default=sa.text(str(_FPS_DEFAULT)),
            ),
        )
        op.add_column(
            table,
            sa.Column(
                "stream_max_frame_bytes",
                sa.Integer(),
                nullable=False,
                server_default=sa.text(str(_BYTES_DEFAULT)),
            ),
        )
        op.create_check_constraint(
            f"ck_{table}_stream_max_fps",
            table,
            f"stream_max_fps BETWEEN {_FPS_MIN} AND {_FPS_MAX}",
        )
        op.create_check_constraint(
            f"ck_{table}_stream_max_frame_bytes",
            table,
            f"stream_max_frame_bytes BETWEEN {_BYTES_MIN} AND {_BYTES_MAX}",
        )
    for table in ("services", "service_revisions"):
        op.create_check_constraint(
            f"ck_{table}_stream",
            table,
            "stream IS NULL OR (jsonb_typeof(stream) = 'object' "
            "AND jsonb_typeof(stream -> 'tools') = 'array' "
            "AND jsonb_typeof(stream -> 'kinds') = 'array')",
        )


def downgrade() -> None:
    bind = op.get_bind()
    for table, column, test in (
        ("service_tool_settings", "live_view", "live_view IS NOT NULL"),
        ("services", "stream", "stream IS NOT NULL"),
        ("service_revisions", "stream", "stream IS NOT NULL"),
        ("environment_tools", "live_view", "live_view"),
    ):
        if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {test} LIMIT 1")).first():
            raise RuntimeError(
                f"Cannot downgrade 0214 while {table}.{column} holds a live view setting: "
                "remove it first."
            )
    for table in ("services", "service_revisions"):
        op.drop_constraint(f"ck_{table}_stream", table, type_="check")
    for table in _LIMIT_TABLES:
        op.drop_constraint(f"ck_{table}_stream_max_frame_bytes", table, type_="check")
        op.drop_constraint(f"ck_{table}_stream_max_fps", table, type_="check")
        op.drop_column(table, "stream_max_frame_bytes")
        op.drop_column(table, "stream_max_fps")
    op.drop_column("environment_tools", "live_view")
    op.drop_column("services", "stream_daemon_safe")
    op.drop_column("service_revisions", "stream")
    op.drop_column("services", "stream")
    op.drop_column("service_tool_settings", "live_view")
