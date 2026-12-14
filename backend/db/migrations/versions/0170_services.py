"""Services: kind 'service', services, service_revisions.

Revision ID: 0170
Revises: 0169
Create Date: 2026-10-29

admin-written tool functions (Python or Node.js) that run as the
employee in a sandbox. The "one ``mcp_servers`` row + 1:1 sidecar" shape of
environments (0130):

- ``mcp_servers_kind_check`` gains ``service``;
  ``ck_mcp_servers_base_url_required`` lets a service, like an environment,
  have no ``base_url``. Authentication reuses the existing ``mcp_servers``
  columns.
- ``services`` - ``id`` is the PK and the FK to ``mcp_servers.id`` (``ON
  DELETE CASCADE``): ``runtime`` (python | node, immutable by the service
  layer), ``source`` (TEXT, at most 256 KiB), the image fields with the names
  and CHECKs of ``execution_environments`` (``base_image``, ``packages``,
  ``pip_packages`` - python only, ``npm_packages`` - node only,
  ``allow_install_scripts``), ``network_allowlist`` TEXT[] (at most 64),
  ``call_timeout_seconds`` 1..600 (default 60), ``max_concurrent_calls``
  1..64 (default 8), timestamps.
- ``service_revisions`` - one row per saved source-or-image change
  (``ON DELETE CASCADE`` from ``services``): the frozen ``source`` /
  ``source_hash`` / ``image_hash`` / ``runtime``, ``status`` (queued |
  running | succeeded | failed), ``error``, ``tools`` JSONB, ``requested_by``,
  timestamps; at most one open revision per (service, source hash, image
  hash).
- ``environment_builds.environment_id`` re-points its FK from
  ``execution_environments.id`` to ``mcp_servers.id`` (the same values, since
  an environment's id IS its server's), so the one job table builds images
  for both kinds; it gains ``service_runtime_version`` (NULL for an
  environment's build) and ``interrupted`` (a failure that was not the build's
  own: stopped, stale or superseded).
- ``ck_audit_admin_actions_action_type`` gains ``service_created`` /
  ``service_updated`` / ``service_deleted`` / ``service_build_requested``.

Downgrade: refuses while any ``kind='service'`` server exists (the narrowed
kind CHECK could not be restored over it); otherwise drops both tables,
restores the builds FK and the CHECKs, and restores the action-type CHECK
``NOT VALID`` (``audit_admin_actions`` is append-only - the 0114 / 0120 / 0123
/ 0140 / 0149 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

revision = "0170"
down_revision = "0169"
branch_labels = None
depends_on = None

_KIND_CHECK = "mcp_servers_kind_check"
_BASE_URL_CHECK = "ck_mcp_servers_base_url_required"
_SERVICES = "services"
_REVISIONS = "service_revisions"
_BUILDS = "environment_builds"
_BUILDS_FK = "environment_builds_environment_id_fkey"

# Frozen as literals (never imported from backend.constants or the enums): a
# migration states the schema as it was decided, whatever a constant later
# becomes.
_KIND_OLD = ("native_mcp", "wrapper", "local", "environment", "builtin")
_KIND_NEW = _KIND_OLD + ("service",)
_NO_URL_OLD = ("local", "environment", "builtin")
_NO_URL_NEW = _NO_URL_OLD + ("service",)
_BASE_IMAGE_DEFAULT = "debian:trixie-slim"
_MAX_PACKAGES = 200
_MAX_SPECS = 200
_MAX_ALLOWLIST = 64
_SOURCE_MAX_BYTES = 262144
_PACKAGE = "[a-z0-9][a-z0-9+.-]*[a-z0-9+.]"
_TIMEOUT_DEFAULT, _TIMEOUT_MIN, _TIMEOUT_MAX = 60, 1, 600
_CALLS_DEFAULT, _CALLS_MIN, _CALLS_MAX = 8, 1, 64

# The patterns of backend/environments/image.py at this revision (0159's).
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

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"
# The 0149 set (0150-0168 did not change it; 0169 added user_usage_visibility_changed).
_ACTION_VALUES_OLD = (
    "skill_drafted",
    "skill_confirmed",
    "rbac_suggested",
    "rbac_confirmed",
    "mcp_discovered",
    "config_fix_applied",
    "agent_draft",
    "provider_deleted",
    "model_created",
    "model_updated",
    "model_deleted",
    "wrapper_created",
    "wrapper_updated",
    "wrapper_deleted",
    "wrapper_discovery_drafted",
    "wrapper_operation_tested",
    "role_created",
    "role_updated",
    "role_deleted",
    "local_server_created",
    "local_server_updated",
    "local_server_deleted",
    "local_server_tools_promoted",
    "chat_policy_updated",
    "automation_block_created",
    "automation_block_updated",
    "automation_block_deleted",
    "persona_created",
    "persona_updated",
    "persona_deleted",
    "persona_skill_attached",
    "persona_skill_detached",
    "persona_granted",
    "persona_revoked",
    "blueprint_created",
    "blueprint_updated",
    "blueprint_deleted",
    "blueprint_published",
    "blueprint_unpublished",
    "persona_automation_attached",
    "persona_automation_detached",
    "user_created",
    "user_credential_reset",
    "user_deactivated",
    "user_reactivated",
    "user_role_changed",
    "user_deleted",
    "user_persona_connected",
    "user_persona_disconnected",
    "security_profile_created",
    "security_profile_updated",
    "security_profile_deleted",
    "user_security_profile_changed",
    "persona_server_attached",
    "persona_server_updated",
    "persona_server_detached",
    "user_debug_enabled_changed",
    "model_chain_created",
    "model_chain_updated",
    "model_chain_deleted",
    "execution_environment_created",
    "execution_environment_updated",
    "execution_environment_deleted",
    "execution_environment_build_requested",
    "execution_environment_test_requested",
    "environment_session_stopped",
    "builtin_tool_settings_updated",
    "environment_helper_deleted",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "service_created",
    "service_updated",
    "service_deleted",
    "service_build_requested",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(f"'{v}'" for v in values)})"


def _base_url_expr(no_url_kinds: tuple[str, ...]) -> str:
    return f"{_in('kind', no_url_kinds)} OR base_url IS NOT NULL"


def _spec_check(column: str, pattern: str, enabled: str) -> str:
    return (
        f"cardinality({column}) <= {_MAX_SPECS} "
        f"AND array_position({column}, NULL) IS NULL "
        f"AND cardinality(string_to_array(array_to_string({column}, ' '), ' ')) "
        f"= cardinality({column}) "
        f"AND (cardinality({column}) = 0 OR "
        f"({enabled} AND array_to_string({column}, ' ') ~ '^{pattern}( {pattern})*$'))"
    )


def _timestamp(name: str) -> sa.Column:
    return sa.Column(
        name, sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text("now()")
    )


def upgrade() -> None:
    op.drop_constraint(_KIND_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_KIND_CHECK, "mcp_servers", _in("kind", _KIND_NEW))
    op.drop_constraint(_BASE_URL_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_BASE_URL_CHECK, "mcp_servers", _base_url_expr(_NO_URL_NEW))

    op.create_table(
        _SERVICES,
        sa.Column(
            "id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("runtime", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False, server_default=""),
        sa.Column("base_image", sa.Text(), nullable=False, server_default=_BASE_IMAGE_DEFAULT),
        sa.Column(
            "packages", ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'::text[]")
        ),
        sa.Column(
            "pip_packages",
            ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column(
            "npm_packages",
            ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column("allow_install_scripts", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "network_allowlist",
            ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column(
            "call_timeout_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_TIMEOUT_DEFAULT)),
        ),
        sa.Column(
            "max_concurrent_calls",
            sa.Integer(),
            nullable=False,
            server_default=sa.text(str(_CALLS_DEFAULT)),
        ),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.CheckConstraint(_in("runtime", ("python", "node")), name="ck_services_runtime"),
        sa.CheckConstraint(
            f"octet_length(source) <= {_SOURCE_MAX_BYTES}", name="ck_services_source"
        ),
        sa.CheckConstraint("btrim(base_image) <> ''", name="ck_services_base_image"),
        sa.CheckConstraint(
            f"cardinality(packages) <= {_MAX_PACKAGES} "
            "AND array_position(packages, NULL) IS NULL "
            "AND cardinality(string_to_array(array_to_string(packages, ','), ',')) "
            "= cardinality(packages) "
            "AND (cardinality(packages) = 0 OR array_to_string(packages, ',') ~ "
            f"'^{_PACKAGE}(,{_PACKAGE})*$')",
            name="ck_services_packages",
        ),
        sa.CheckConstraint(
            _spec_check("pip_packages", _PIP, "runtime = 'python'"),
            name="ck_services_pip_packages",
        ),
        sa.CheckConstraint(
            _spec_check("npm_packages", _NPM, "runtime = 'node'"),
            name="ck_services_npm_packages",
        ),
        sa.CheckConstraint(
            f"cardinality(network_allowlist) <= {_MAX_ALLOWLIST} "
            "AND array_position(network_allowlist, NULL) IS NULL",
            name="ck_services_network_allowlist",
        ),
        sa.CheckConstraint(
            f"call_timeout_seconds BETWEEN {_TIMEOUT_MIN} AND {_TIMEOUT_MAX}",
            name="ck_services_call_timeout",
        ),
        sa.CheckConstraint(
            f"max_concurrent_calls BETWEEN {_CALLS_MIN} AND {_CALLS_MAX}",
            name="ck_services_max_concurrent_calls",
        ),
    )

    op.create_table(
        _REVISIONS,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "service_id",
            UUID(as_uuid=True),
            sa.ForeignKey("services.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_hash", sa.Text(), nullable=False),
        sa.Column("image_hash", sa.Text(), nullable=False),
        sa.Column("runtime", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="queued"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("tools", JSONB(), nullable=True),
        sa.Column(
            "requested_by",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint(
            _in("status", ("queued", "running", "succeeded", "failed")),
            name="ck_service_revisions_status",
        ),
        sa.CheckConstraint(_in("runtime", ("python", "node")), name="ck_service_revisions_runtime"),
        sa.CheckConstraint(
            "source_hash ~ '^[a-f0-9]{64}$' AND image_hash ~ '^[a-f0-9]{64}$'",
            name="ck_service_revisions_hashes",
        ),
        sa.CheckConstraint(
            "(status IN ('queued', 'running')) = (finished_at IS NULL)",
            name="ck_service_revisions_finished",
        ),
        sa.CheckConstraint(
            "tools IS NULL OR jsonb_typeof(tools) = 'array'", name="ck_service_revisions_tools"
        ),
    )
    op.create_index(
        "uq_service_revisions_open",
        _REVISIONS,
        ["service_id", "source_hash", "image_hash"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index("ix_service_revisions_service", _REVISIONS, ["service_id", "created_at"])
    op.create_index(
        "ix_service_revisions_queued",
        _REVISIONS,
        ["created_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )

    # One job table for both kinds' images: the FK follows the shared id.
    op.add_column(_BUILDS, sa.Column("service_runtime_version", sa.Integer(), nullable=True))
    op.add_column(
        _BUILDS,
        sa.Column("interrupted", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.drop_constraint(_BUILDS_FK, _BUILDS, type_="foreignkey")
    op.create_foreign_key(
        _BUILDS_FK, _BUILDS, "mcp_servers", ["environment_id"], ["id"], ondelete="CASCADE"
    )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT, _ACTION_TABLE, _in("action_type", _ACTION_VALUES_NEW)
    )


def downgrade() -> None:
    bind = op.get_bind()
    present = bind.execute(
        sa.text("SELECT count(*) FROM mcp_servers WHERE kind = 'service'")
    ).scalar_one()
    if present:
        raise RuntimeError(
            f"Refusing to downgrade 0170: {present} service(s) exist. Delete them first."
        )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _in("action_type", _ACTION_VALUES_OLD),
        postgresql_not_valid=True,
    )

    op.drop_constraint(_BUILDS_FK, _BUILDS, type_="foreignkey")
    op.create_foreign_key(
        _BUILDS_FK,
        _BUILDS,
        "execution_environments",
        ["environment_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_column(_BUILDS, "interrupted")
    op.drop_column(_BUILDS, "service_runtime_version")

    op.drop_table(_REVISIONS)
    op.drop_table(_SERVICES)

    op.drop_constraint(_BASE_URL_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_BASE_URL_CHECK, "mcp_servers", _base_url_expr(_NO_URL_OLD))
    op.drop_constraint(_KIND_CHECK, "mcp_servers", type_="check")
    op.create_check_constraint(_KIND_CHECK, "mcp_servers", _in("kind", _KIND_OLD))
