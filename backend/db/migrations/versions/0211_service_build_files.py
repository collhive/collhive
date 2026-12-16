"""Pinned build-time files for services.

Revision ID: 0211
Revises: 0210
Create Date: 2026-12-16

``services.files`` (jsonb NOT NULL, default ``[]``): the files the service's DRAFT image build
fetches, the same entries and rules as ``execution_environments.files`` (migration 0189). The
CHECK ``ck_services_files`` is the same shape check (the credential, private-address, duplicate
and nesting rules are the service layer's and the runner's, ``backend/environments/build_files.py``).
A build freezes the list in ``environment_builds.files`` (which 0189 added and service builds
share), so a revision's image is built from what the draft held when it was queued.
``service_revisions.files`` (jsonb NOT NULL, default ``[]``): the same list frozen on a revision
when it is queued, which is what an export of that version carries (the build rows are pruned).

The upgrade changes nothing for an existing install: every service has no files, so its image
hash is unchanged. Downgrade refuses while a service holds files (the old model could not
express them).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0211"
down_revision = "0210"
branch_labels = None
depends_on = None

# The shape check of 0189, frozen here as literals.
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


def upgrade() -> None:
    op.add_column(
        "services",
        sa.Column(
            "files",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_check_constraint("ck_services_files", "services", _FILES_CHECK)
    op.add_column(
        "service_revisions",
        sa.Column(
            "files",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "ck_service_revisions_files", "service_revisions", "jsonb_typeof(files) = 'array'"
    )


def downgrade() -> None:
    bind = op.get_bind()
    for table in ("services", "service_revisions"):
        if bind.execute(
            sa.text(f"SELECT 1 FROM {table} WHERE jsonb_array_length(files) > 0 LIMIT 1")
        ).first():
            raise RuntimeError(
                "Cannot downgrade 0211 while a service or one of its versions has pinned "
                "build-time files: remove the files first."
            )
    op.drop_constraint("ck_service_revisions_files", "service_revisions", type_="check")
    op.drop_column("service_revisions", "files")
    op.drop_constraint("ck_services_files", "services", type_="check")
    op.drop_column("services", "files")
