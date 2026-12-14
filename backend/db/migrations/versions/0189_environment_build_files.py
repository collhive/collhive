"""Pinned build-time files for environments.

Revision ID: 0189
Revises: 0188
Create Date: 2026-11-09

* ``execution_environments.files`` (jsonb NOT NULL, default ``[]``): the files the image build
  fetches, each ``{url, sha256, path, unpack, strip_components}``. CHECK
  ``ck_execution_environments_files``: a list of at most 32 objects, each with an ``https://`` url, a 64-character lower-case hex
  sha256, a path under ``/opt/`` or ``/usr/local/share/`` made of plain names (no ``.`` or
  ``..`` component, never the runtime's reserved path, which the CHECK text names), a boolean ``unpack`` and, when present, a whole
  ``strip_components`` from 0 to 3. The credential, private
  address, duplicate-path and nested-path rules need more than a CHECK can say; the service
  and the sandbox runner enforce them (``backend/environments/build_files.py``).
* ``environment_builds.files`` (jsonb NOT NULL, default ``[]``): the frozen copy a build
  fetches, so a later save cannot change what a queued build builds. CHECK
  ``ck_environment_builds_files``: a list.

The upgrade changes nothing for an existing install: every environment has no files, so its
image hash is unchanged and no image is rebuilt.

Downgrade refuses while an environment or a build has files (the old model could not express
them);
otherwise it drops the constraints and the columns. The patterns are frozen here as literals.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0189"
down_revision = "0188"
branch_labels = None
depends_on = None

_ENVIRONMENTS = "execution_environments"
_BUILDS = "environment_builds"

_ENTRY = (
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
    '&& !(@.path like_regex "^/opt/collhive(/|$)")'
)
_FILES_CHECK = (
    "jsonb_typeof(files) = 'array' AND jsonb_array_length(files) <= 32 "
    "AND jsonb_array_length(files) = jsonb_array_length("
    f"jsonb_path_query_array(files, '$[*] ? ({_ENTRY})'))"
)


def _column() -> sa.Column:
    return sa.Column(
        "files",
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        server_default=sa.text("'[]'::jsonb"),
    )


def upgrade() -> None:
    op.add_column(_ENVIRONMENTS, _column())
    op.create_check_constraint("ck_execution_environments_files", _ENVIRONMENTS, _FILES_CHECK)
    op.add_column(_BUILDS, _column())
    op.create_check_constraint(
        "ck_environment_builds_files", _BUILDS, "jsonb_typeof(files) = 'array'"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text(
            "SELECT 1 FROM execution_environments WHERE jsonb_array_length(files) > 0 "
            "UNION ALL SELECT 1 FROM environment_builds WHERE jsonb_array_length(files) > 0 "
            "LIMIT 1"
        )
    ).first():
        raise RuntimeError(
            "Cannot downgrade 0189 while an environment or a build has pinned build-time "
            "files: remove the files from those environments and delete their builds first."
        )
    op.drop_constraint("ck_environment_builds_files", _BUILDS, type_="check")
    op.drop_column(_BUILDS, "files")
    op.drop_constraint("ck_execution_environments_files", _ENVIRONMENTS, type_="check")
    op.drop_column(_ENVIRONMENTS, "files")
