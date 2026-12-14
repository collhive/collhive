"""Pip and npm package lists baked into an execution environment's image.

Revision ID: 0159
Revises: 0158
Create Date: 2026-10-23

Decisions 2026-10-23: two boxes (Python, Node.js) each reveal a package
list installed into the image; install scripts are blocked unless a
per-environment switch allows them; a build records the versions it resolved.

``execution_environments``:

- ``python_enabled`` / ``node_enabled`` BOOLEAN NOT NULL DEFAULT false.
- ``pip_packages`` / ``npm_packages`` TEXT[] NOT NULL DEFAULT '{}', each with a
  CHECK: at most 200 entries, no NULL entry, every entry matching the same
  allowlist pattern the service applies (a name with an optional version), and
  a non-empty list only while its box is on.
- ``allow_install_scripts`` BOOLEAN NOT NULL DEFAULT false.

``environment_builds``: the same five columns (a build freezes the definition
it builds) and ``installed`` JSONB NULL (``{"pip": [[name, version]], "npm":
[...]}`` of a succeeded build).

Every existing row keeps its image hash (the new fields join the hash only
while a box is on), so no image is rebuilt by this migration.

Downgrade drops the CHECKs and the columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "0159"
down_revision = "0158"
branch_labels = None
depends_on = None

_ENVS = "execution_environments"
_BUILDS = "environment_builds"
_MAX = 200

# The patterns of backend/environments/image.py at this revision, frozen here (each
# starts with a lookahead refusing a name ending in an archive / wheel extension).
_PIP = (
    r"(?![^ ]*\.(?:[wW][hH][lL]|[zZ][iI][pP]|[tT][aA][rR]|[tT][gG][zZ]|[tT][aA][rR]\.["
    r"gG][zZ]|[tT][aA][rR]\.[bB][zZ]2|[tT][bB][zZ]|[tT][aA][rR]\.[xX][zZ]|[tT][xX][zZ]"
    r")(?:[=!<>~, ]|$))[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?(?:(?:==|!=|<=|>"
    r"=|~=|<|>)[0-9A-Za-z][0-9A-Za-z.+!_*-]{0,63}(?:,(?:==|!=|<=|>=|~=|<|>)[0-9A-Za-z]"
    r"[0-9A-Za-z.+!_*-]{0,63}){0,7})?"
)
_NPM = (
    r"(?![^ ]*\.(?:[wW][hH][lL]|[zZ][iI][pP]|[tT][aA][rR]|[tT][gG][zZ]|[tT][aA][rR]\.["
    r"gG][zZ]|[tT][aA][rR]\.[bB][zZ]2|[tT][bB][zZ]|[tT][aA][rR]\.[xX][zZ]|[tT][xX][zZ]"
    r")(?:@| |$))(?:@[a-z0-9](?:[a-z0-9._~-]{0,212}[a-z0-9])?/)?[a-z0-9](?:[a-z0-9._~-"
    r"]{0,212}[a-z0-9])?(?:@[0-9A-Za-z^~<>=*][0-9A-Za-z.+^~<>=*-]{0,63})?"
)


def _check(column: str, pattern: str, enabled: str) -> str:
    return (
        f"cardinality({column}) <= {_MAX} "
        f"AND array_position({column}, NULL) IS NULL "
        # No element may hide the separator: splitting the joined string again
        # must give back as many elements.
        f"AND cardinality(string_to_array(array_to_string({column}, ' '), ' ')) "
        f"= cardinality({column}) "
        f"AND (cardinality({column}) = 0 OR "
        f"({enabled} AND array_to_string({column}, ' ') ~ '^{pattern}( {pattern})*$'))"
    )


def _flags(table: str) -> None:
    for column in ("python_enabled", "node_enabled", "allow_install_scripts"):
        op.add_column(
            table,
            sa.Column(column, sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    for column in ("pip_packages", "npm_packages"):
        op.add_column(
            table,
            sa.Column(
                column, ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'::text[]")
            ),
        )


def upgrade() -> None:
    _flags(_ENVS)
    _flags(_BUILDS)
    op.add_column(_BUILDS, sa.Column("installed", JSONB(), nullable=True))
    op.create_check_constraint(
        "ck_execution_environments_pip_packages",
        _ENVS,
        _check("pip_packages", _PIP, "python_enabled"),
    )
    op.create_check_constraint(
        "ck_execution_environments_npm_packages",
        _ENVS,
        _check("npm_packages", _NPM, "node_enabled"),
    )


def downgrade() -> None:
    op.drop_constraint("ck_execution_environments_npm_packages", _ENVS, type_="check")
    op.drop_constraint("ck_execution_environments_pip_packages", _ENVS, type_="check")
    op.drop_column(_BUILDS, "installed")
    for table in (_BUILDS, _ENVS):
        for column in (
            "npm_packages",
            "pip_packages",
            "allow_install_scripts",
            "node_enabled",
            "python_enabled",
        ):
            op.drop_column(table, column)
