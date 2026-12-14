"""Structured argv templates: tokens and "only when" groups.

Revision ID: 0134
Revises: 0133
Create Date: 2026-10-13

The 2026-10-13 argv-rendering decision —
``environment_tools.argv_template`` TEXT[] -> JSONB. Each item is a token
(a JSON string) or a group ``{"when": "<param>", "tokens": ["<token>", ...]}``
whose tokens the renderer includes only when its condition holds. Every
existing ``TEXT[]`` token becomes the identical JSON string, in order
(``to_jsonb``), so a stored template means exactly what it meant before.

``ck_environment_tools_argv_template`` is rewritten for the new shape: a
JSON array of strings and objects, its first item a string (the program),
holding 1..64 tokens counting every group's ``tokens``. The bound is frozen
here as a literal (``ENVIRONMENT_ARGV_MAX_TOKENS`` today); the group shape
itself is ``backend/environments/validation.py``'s to check.

Downgrade: refused while any template holds a group (a ``TEXT[]`` cannot
hold one, and dropping it would change what the tool runs); otherwise every
JSON string becomes the identical ``TEXT[]`` token again.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0134"
down_revision = "0133"
branch_labels = None
depends_on = None

_TABLE = "environment_tools"
_CHECK = "ck_environment_tools_argv_template"
# Frozen copies (a migration never imports a value that may change later).
_ARGV_MAX_TOKENS = 64
_OLD_CHECK = (
    f"cardinality(argv_template) BETWEEN 1 AND {_ARGV_MAX_TOKENS} "
    "AND array_position(argv_template, NULL) IS NULL"
)
# Each jsonpath call passes silent => true, so a non-array value fails the
# CHECK instead of raising.
_FOREIGN_ITEM = 'strict $[*] ? (@.type() != "string" && @.type() != "object")'
_TOKENS = 'strict $[*] ? (@.type() == "string")'
_GROUP_TOKENS = (
    'strict $[*] ? (@.type() == "object" && exists(@.tokens) '
    '&& @.tokens.type() == "array").tokens[*]'
)
_ANY_GROUP = 'strict $[*] ? (@.type() == "object")'


def _count(path: str) -> str:
    return f"jsonb_array_length(jsonb_path_query_array(argv_template, '{path}', '{{}}', true))"


_NEW_CHECK = (
    "jsonb_typeof(argv_template) = 'array' "
    "AND jsonb_typeof(argv_template -> 0) = 'string' "
    f"AND NOT jsonb_path_exists(argv_template, '{_FOREIGN_ITEM}', '{{}}', true) "
    f"AND {_count(_TOKENS)} + {_count(_GROUP_TOKENS)} "
    f"BETWEEN 1 AND {_ARGV_MAX_TOKENS}"
)


def upgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.execute(
        f"ALTER TABLE {_TABLE} ALTER COLUMN argv_template TYPE JSONB USING to_jsonb(argv_template)"
    )
    op.create_check_constraint(_CHECK, _TABLE, _NEW_CHECK)


def downgrade() -> None:
    bind = op.get_bind()
    groups = bind.execute(
        sa.text(
            f"SELECT count(*) FROM {_TABLE} "
            f"WHERE jsonb_path_exists(argv_template, '{_ANY_GROUP}', '{{}}', true)"
        )
    ).scalar_one()
    if groups:
        raise RuntimeError(
            f"Cannot downgrade below 0134: {groups} declared environment tool(s) use an "
            "'only when' argument group, which a TEXT[] template cannot hold. Remove the "
            "groups (or the tools) first."
        )
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    # ALTER ... USING cannot hold a subquery, so a session-temporary
    # function does the conversion (the column keeps its position).
    op.execute(
        "CREATE FUNCTION pg_temp.collhive_0134_argv_text(template jsonb) RETURNS text[] "
        "LANGUAGE sql IMMUTABLE AS $$ SELECT ARRAY(SELECT e.token FROM "
        "jsonb_array_elements_text(template) WITH ORDINALITY AS e(token, n) ORDER BY e.n) $$"
    )
    op.execute(
        f"ALTER TABLE {_TABLE} ALTER COLUMN argv_template TYPE TEXT[] "
        "USING pg_temp.collhive_0134_argv_text(argv_template)"
    )
    op.execute("DROP FUNCTION pg_temp.collhive_0134_argv_text(jsonb)")
    op.create_check_constraint(_CHECK, _TABLE, _OLD_CHECK)
