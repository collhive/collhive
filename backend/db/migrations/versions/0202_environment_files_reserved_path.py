"""The build-time files' reserved path is ``/opt/collhive``.

Revision ID: 0202
Revises: 0201
Create Date: 2026-12-09

The runtime that services and environments carry lives under ``/opt/collhive``.
Databases created before the product rename carry 0189's
``ck_execution_environments_files`` with the runtime's former directory as the reserved
path. Upgrade drops that constraint by name and creates the one reserving
``/opt/collhive``, whatever the old check said, so an admin's file can't overwrite the
runtime. On a database created since, it recreates the identical check.

Upgrade fails if an environment already pins a file under ``/opt/collhive`` (only possible
on an older database): move that file elsewhere first.

Downgrade restores 0189's constraint, which is now the same check.
"""

from __future__ import annotations

from alembic import op

revision = "0202"
down_revision = "0201"
branch_labels = None
depends_on = None

_TABLE = "execution_environments"
_NAME = "ck_execution_environments_files"


def _check(reserved: str) -> str:
    entry = (
        '@.type() == "object" '
        '&& @.url.type() == "string" && @.sha256.type() == "string" '
        '&& @.path.type() == "string" && @.unpack.type() == "boolean" '
        '&& (!exists(@.strip_components) || (@.strip_components.type() == "number" '
        "&& @.strip_components.floor() == @.strip_components "
        "&& @.strip_components >= 0 && @.strip_components <= 3)) "
        '&& @.url like_regex "^https://[^ ]+$" '
        '&& @.sha256 like_regex "^[0-9a-f]{64}$" '
        '&& @.path like_regex "^/(opt|usr/local/share)/[A-Za-z0-9._+/-]+$" '
        '&& !(@.path like_regex "(^|/)[.]{1,2}(/|$)") '
        '&& !(@.path like_regex "//|/$") '
        f'&& !(@.path like_regex "^{reserved}(/|$)")'
    )
    return (
        "jsonb_typeof(files) = 'array' AND jsonb_array_length(files) <= 32 "
        "AND jsonb_array_length(files) = jsonb_array_length("
        f"jsonb_path_query_array(files, '$[*] ? ({entry})'))"
    )


def upgrade() -> None:
    op.drop_constraint(_NAME, _TABLE, type_="check")
    op.create_check_constraint(_NAME, _TABLE, _check("/opt/collhive"))


def downgrade() -> None:
    op.drop_constraint(_NAME, _TABLE, type_="check")
    op.create_check_constraint(_NAME, _TABLE, _check("/opt/collhive"))
