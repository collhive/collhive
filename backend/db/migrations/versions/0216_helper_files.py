"""Helper files of a workspace or a service.

Revision ID: 0216
Revises: 0215
Create Date: 2026-12-27

A helper file is ``{path, content, executable}``: a small UTF-8 text file that belongs to a
definition and ships with it (decision 2026-12-27, text only, editable in Studio and by the
Studio Assistant). The rules live in ``backend/environments/helper_files.py``.

Storage: one ``helper_files`` jsonb column (NOT NULL, default ``[]``) on each table that already
carries the definition's other versioned parts, rather than a table of its own. The list is
small (at most 32 files and 1 MiB), is read and written whole, and has to be FROZEN with the
thing it ships with (a build, a published version): a copy of a column is how ``files`` and
``source`` are already frozen, whereas a table would need a copy of its rows per build and per
revision, a join in every hash, export and listing, and a clean-up of its own.

* ``execution_environments.helper_files``: the workspace's helpers (an edit needs a rebuild,
  they are part of the image hash).
* ``environment_builds.helper_files``: the copy a build was queued with, so a later edit cannot
  change what a queued build puts in the image.
* ``services.helper_files``: the DRAFT's helpers, versioned with its code.
* ``service_revisions.helper_files``: the copy frozen on a revision when it is queued, what the
  published version's calls and an export of that version carry.

CHECK ``ck_<table>_helper_files`` (the two that hold a live list; a build's and a revision's copy
only need to be a list): a list of at most 32 objects, each with a text ``path`` made of 1 to 4
names of letters, digits, ``.``, ``_`` and ``-`` (none starting with ``.``, so no ``.`` or ``..``),
at most 200 characters, a text ``content`` and a boolean ``executable``; and the JSON text of the
whole list at most 8 MiB (1 MiB of content, escaped). The byte limits per file and in total, the
case-insensitive uniqueness, the folder rule and the reserved names need more than a CHECK can
say: the service layer enforces them.

The upgrade changes nothing for an existing install: every definition has no helpers, so no image
hash or source hash changes. Downgrade refuses while a LIVE list (a workspace's or a service's
draft) holds helpers, which an admin can clear; the frozen copies on builds and versions are dropped with the columns (they
hold what was, not what is). The shapes are frozen here as literals.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0216"
down_revision = "0215"
branch_labels = None
depends_on = None

_NAME = "[A-Za-z0-9_-][A-Za-z0-9._-]*"
_ENTRY = (
    '@.type() == "object" '
    '&& @.path.type() == "string" && @.content.type() == "string" '
    '&& @.executable.type() == "boolean" '
    f'&& @.path like_regex "^{_NAME}(/{_NAME}){{0,3}}$" '
    '&& !(@.path like_regex "^.{201}")'
)
_CHECK = (
    "jsonb_typeof(helper_files) = 'array' AND jsonb_array_length(helper_files) <= 32 "
    "AND jsonb_array_length(helper_files) = jsonb_array_length("
    f"jsonb_path_query_array(helper_files, '$[*] ? ({_ENTRY})')) "
    "AND octet_length(helper_files::text) <= 8388608"
)
_LIST_CHECK = "jsonb_typeof(helper_files) = 'array'"

# table -> CHECK constraint name -> CHECK text
_TABLES = (
    ("execution_environments", "ck_execution_environments_helper_files", _CHECK),
    ("environment_builds", "ck_environment_builds_helper_files", _LIST_CHECK),
    ("services", "ck_services_helper_files", _CHECK),
    ("service_revisions", "ck_service_revisions_helper_files", _LIST_CHECK),
)


def upgrade() -> None:
    for table, constraint, check in _TABLES:
        op.add_column(
            table,
            sa.Column(
                "helper_files",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default=sa.text("'[]'::jsonb"),
            ),
        )
        op.create_check_constraint(constraint, table, check)


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("execution_environments", "services"):
        if bind.execute(
            sa.text(f"SELECT 1 FROM {table} WHERE jsonb_array_length(helper_files) > 0 LIMIT 1")
        ).first():
            raise RuntimeError(
                f"Cannot downgrade 0216 while a row of {table} has helper files: remove the "
                "helper files from those workspaces and services first."
            )
    # A published version's frozen helpers are what its calls import: dropping them would break
    # every call of that service with an ImportError, so refuse (the draft may be clear).
    if bind.execute(
        sa.text(
            "SELECT 1 FROM services s JOIN service_revisions r ON r.id = s.published_revision_id "
            "WHERE jsonb_array_length(r.helper_files) > 0 LIMIT 1"
        )
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0216 while a published service version has helper files: publish "
            "a version without helper files for each such service first."
        )
    for table, constraint, _check in reversed(_TABLES):
        op.drop_constraint(constraint, table, type_="check")
        op.drop_column(table, "helper_files")
