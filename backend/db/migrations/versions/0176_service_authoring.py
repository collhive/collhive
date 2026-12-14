"""Service authoring: published revision, version numbers, secrets.

Revision ID: 0176
Revises: 0175
Create Date: 2026-10-31

- ``services.published_revision_id`` (UUID NULL, FK ``service_revisions.id`` ON DELETE SET NULL),
  ``published_at`` and ``published_by`` (FK ``users.id`` ON DELETE SET NULL): the revision
  employees call. A save writes a new unpublished revision; Publish (or a rollback, which is
  publishing an older revision) moves this pointer. CHECK: a published revision has a time.
  Existing services keep serving what they served: each is backfilled to its newest succeeded
  revision (the rule's answer for a service whose current definition succeeded).
- ``service_revisions.number`` (INTEGER NOT NULL, unique per service): the "v7" an admin reads,
  backfilled by creation order and set on insert by a BEFORE INSERT trigger.
- ``service_secrets``: a service's named, write-only, ``pgp_sym_encrypt``-ed secrets
  (PK service + name, ``ON DELETE CASCADE``).
- ``ck_audit_admin_actions_action_type`` gains ``service_published``, ``service_secret_set``,
  ``service_secret_cleared``, ``service_tried`` and ``service_container_stopped``.

Downgrade drops all of it (the audit column stays nullable); the narrowed audit CHECK is ``NOT VALID`` (``audit_admin_actions`` is
append-only - the 0171 precedent).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0176"
down_revision = "0175"
branch_labels = None
depends_on = None

_TABLE = "audit_admin_actions"
_CONSTRAINT = "ck_audit_admin_actions_action_type"
# Frozen as literals: the set 0171 left, then this migration's additions.
_OLD = (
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
    "user_usage_visibility_changed",
    "service_created",
    "service_updated",
    "service_deleted",
    "service_build_requested",
    "service_revision_requested",
)
_NEW = _OLD + (
    "service_published",
    "service_secret_set",
    "service_secret_cleared",
    "service_tried",
    "service_container_stopped",
)

_SECRET_NAME = "[A-Z][A-Z0-9_]{0,63}"
_SYSTEM_ROW_CHECK = "ck_audit_admin_actions_system_row"
_TRIGGER = "service_revisions_set_number"
_FUNCTION = "service_revisions_set_number"


def _in(values: tuple[str, ...]) -> str:
    return f"action_type IN ({', '.join(f"'{v}'" for v in values)})"


def upgrade() -> None:
    op.add_column("service_revisions", sa.Column("number", sa.Integer(), nullable=True))
    op.execute(
        """
        UPDATE service_revisions r SET number = n.rn
        FROM (
            SELECT id, row_number() OVER (PARTITION BY service_id ORDER BY created_at, id) AS rn
            FROM service_revisions
        ) n WHERE n.id = r.id
        """
    )
    op.alter_column("service_revisions", "number", nullable=False)
    op.create_unique_constraint(
        "uq_service_revisions_number", "service_revisions", ["service_id", "number"]
    )
    op.execute(
        f"""
        CREATE FUNCTION {_FUNCTION}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.number IS NULL THEN
                PERFORM pg_advisory_xact_lock(hashtextextended(NEW.service_id::text, 947));
                SELECT COALESCE(MAX(number), 0) + 1 INTO NEW.number
                FROM service_revisions WHERE service_id = NEW.service_id;
            END IF;
            RETURN NEW;
        END $$
        """
    )
    op.execute(
        f"CREATE TRIGGER {_TRIGGER} BEFORE INSERT ON service_revisions "
        f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )

    op.add_column("services", sa.Column("published_revision_id", UUID(as_uuid=True), nullable=True))
    op.add_column("services", sa.Column("published_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.add_column("services", sa.Column("published_by", UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_services_published_revision",
        "services",
        "service_revisions",
        ["published_revision_id"],
        ["id"],
        # NO ACTION (checked at the end of the statement): a delete of the published
        # revision alone (a prune racing a rollback) fails loudly, while deleting the
        # whole service still cascades both rows.
    )
    op.create_foreign_key(
        "fk_services_published_by",
        "services",
        "users",
        ["published_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.execute(
        """
        UPDATE services s SET published_revision_id = n.id,
                              published_at = COALESCE(n.finished_at, n.created_at)
        FROM (
            SELECT DISTINCT ON (r.service_id) r.id, r.service_id, r.finished_at, r.created_at
            FROM service_revisions r JOIN services sv ON sv.id = r.service_id
            WHERE r.status = 'succeeded'
            ORDER BY r.service_id,
                (r.source_hash = encode(sha256(convert_to(sv.source, 'UTF8')), 'hex')) DESC,
                COALESCE(r.finished_at, r.created_at) DESC, r.created_at DESC
        ) n WHERE n.service_id = s.id
        """
    )
    op.add_column(
        "service_revisions", sa.Column("published_at", sa.TIMESTAMP(timezone=True), nullable=True)
    )
    op.add_column("service_revisions", sa.Column("published_by", UUID(as_uuid=True), nullable=True))
    op.add_column(
        "service_revisions",
        sa.Column(
            "published_automatically", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )
    op.create_foreign_key(
        "fk_service_revisions_published_by",
        "service_revisions",
        "users",
        ["published_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.execute(
        """
        UPDATE service_revisions r SET published_at = s.published_at
        FROM services s WHERE s.published_revision_id = r.id
        """
    )
    op.add_column("service_revisions", sa.Column("rebuild_of", UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_service_revisions_rebuild_of",
        "service_revisions",
        "service_revisions",
        ["rebuild_of"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        "ck_services_published",
        "services",
        "published_revision_id IS NULL OR published_at IS NOT NULL",
    )

    op.create_table(
        "service_secrets",
        sa.Column(
            "service_id",
            UUID(as_uuid=True),
            sa.ForeignKey("services.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("value", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_by",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.CheckConstraint(f"name ~ '^{_SECRET_NAME}$'", name="ck_service_secrets_name"),
    )

    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(_CONSTRAINT, _TABLE, _in(_NEW))
    # A row the system writes itself (an automatic publish) has no admin. Exactly
    # those rows say so: NULL admin <=> confirmed_payload.automatic = true.
    op.alter_column(_TABLE, "admin_user_id", nullable=True)
    op.create_check_constraint(
        _SYSTEM_ROW_CHECK,
        _TABLE,
        (
            "(admin_user_id IS NULL) = (action_type = 'service_published' "
            "AND COALESCE(confirmed_payload->>'automatic', '') = 'true')"
        ),
    )


def downgrade() -> None:
    op.drop_constraint(_SYSTEM_ROW_CHECK, _TABLE, type_="check")
    # The column stays nullable: a system row may exist, and an append-only table is
    # not rewritten (the 0171 / 0175 precedent for audit tables).
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(_CONSTRAINT, _TABLE, _in(_OLD), postgresql_not_valid=True)

    op.drop_table("service_secrets")
    op.drop_constraint("ck_services_published", "services", type_="check")
    op.drop_constraint("fk_services_published_by", "services", type_="foreignkey")
    op.drop_constraint("fk_services_published_revision", "services", type_="foreignkey")
    op.drop_column("services", "published_by")
    op.drop_column("services", "published_at")
    op.drop_column("services", "published_revision_id")
    op.execute(f"DROP TRIGGER {_TRIGGER} ON service_revisions")
    op.execute(f"DROP FUNCTION {_FUNCTION}()")
    op.drop_constraint("uq_service_revisions_number", "service_revisions", type_="unique")
    op.drop_constraint("fk_service_revisions_published_by", "service_revisions", type_="foreignkey")
    op.drop_column("service_revisions", "published_automatically")
    op.drop_column("service_revisions", "published_by")
    op.drop_column("service_revisions", "published_at")
    op.drop_constraint("fk_service_revisions_rebuild_of", "service_revisions", type_="foreignkey")
    op.drop_column("service_revisions", "rebuild_of")
    op.drop_column("service_revisions", "number")
