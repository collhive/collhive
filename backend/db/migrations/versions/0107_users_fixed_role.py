"""users.role (admin | user) replaces the roles table.

Revision ID: 0107
Revises: 0106
Create Date: 2026-09-24

Breaking by design, no backfill owed beyond the role itself (maintainer,
2026-09-23). Access is persona connections filtered by the
security profile; role grants and per-role chat policies were already
inert. What a role still decided was one bit: admin portal or not. That
bit becomes a fixed enum on the user.

Upgrade:

1. ``users.role TEXT`` is added and populated from the user's current
   role: ``roles.is_admin = true`` becomes ``'admin'``, anything else
   ``'user'``. Every account whose former role was neither an admin role
   nor the seeded ``employee`` role is printed first (email and former
   role name), so an operator sees which accounts were folded into
   ``user`` from a custom role.
2. The column becomes ``NOT NULL`` with ``CHECK (role IN ('admin',
   'user'))`` (``ck_users_role``, ``backend.db.constants.UserRole``).
3. ``users.role_id`` is dropped, then ``role_skill_assignments``,
   ``role_chat_policies`` and ``roles``, in that order. Their rows are
   gone for good.

Downgrade recreates the three tables with their pre-0107 shape but EMPTY
of grants and chat policies, inserts one ``roles`` row per enum value
(``admin`` with ``is_admin = true`` for ``'admin'``; ``employee`` with
``is_admin = false`` for ``'user'`` — the name the legacy seed gave the
plain employee role, so a later re-upgrade does not report every user as
folded from a custom role), points each user's restored ``role_id`` at
the row for their ``role``, and drops ``users.role``. The dev-bypass seed
user (``sso_subject = 'dev:bypass'``), when one exists, gets a third row of
its own, ``dev-admin`` (``is_admin = true``; not created when there is no
seed user, so production gets exactly two rows): legacy code identifies the seed ROLE
through that user and hides/freezes it, so pointing it at ``admin`` would
swallow the real admin role. Custom roles, grants and
per-role chat policies are not restored: they were dropped on upgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0107"
down_revision = "0106"
branch_labels = None
depends_on = None

# The role ``backend.db.seed.seed_roles`` created for new SSO users before
# a plain employee account, not a custom role worth reporting.
_SEEDED_EMPLOYEE_ROLE = "employee"
# Downgrade only: the legacy dev-bypass seed role and the seed user's marker
# (literals, not imports — a migration must not depend on today's code).
_DEV_SEED_ROLE = "dev-admin"
_DEV_SSO_SUBJECT = "dev:bypass"


def _print_folded_accounts(bind) -> None:
    rows = bind.execute(
        sa.text(
            "SELECT u.email, r.name FROM users u JOIN roles r ON r.id = u.role_id "
            "WHERE NOT r.is_admin AND r.name <> :employee ORDER BY r.name, u.email"
        ),
        {"employee": _SEEDED_EMPLOYEE_ROLE},
    ).all()
    if not rows:
        return
    print(
        f"Migration 0107: {len(rows)} account(s) had a role that was neither an admin "
        f"role nor '{_SEEDED_EMPLOYEE_ROLE}'; each is now role 'user':",
        flush=True,
    )
    for email, role_name in rows:
        print(f"  {email} (former role: {role_name})", flush=True)


def upgrade() -> None:
    bind = op.get_bind()
    op.add_column("users", sa.Column("role", sa.Text(), nullable=True))
    _print_folded_accounts(bind)
    op.execute(
        "UPDATE users SET role = CASE WHEN r.is_admin THEN 'admin' ELSE 'user' END "
        "FROM roles r WHERE r.id = users.role_id"
    )
    op.alter_column("users", "role", nullable=False)
    op.create_check_constraint("ck_users_role", "users", "role IN ('admin', 'user')")

    op.drop_column("users", "role_id")
    op.drop_table("role_skill_assignments")
    op.drop_table("role_chat_policies")
    op.drop_table("roles")


def downgrade() -> None:
    op.create_table(
        "roles",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute(
        "INSERT INTO roles (id, name, description, is_admin) VALUES "
        "(gen_random_uuid(), 'admin', 'Full administrative access', true), "
        "(gen_random_uuid(), 'employee', 'Default role for new SSO users', false)"
    )
    # Only when a dev-bypass seed user exists: with
    # none (production, or a dev DB whose seed was deleted) a stray
    # 'dev-admin' row would make legacy code's collision guard refuse the
    # next dev sign-in, and leave an admin-rights role nobody holds.
    op.execute(
        "INSERT INTO roles (id, name, description, is_admin) "
        f"SELECT gen_random_uuid(), '{_DEV_SEED_ROLE}', 'Dev bypass admin', true "
        f"WHERE EXISTS (SELECT 1 FROM users WHERE sso_subject = '{_DEV_SSO_SUBJECT}')"
    )

    op.create_table(
        "role_chat_policies",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "role_id",
            UUID(as_uuid=True),
            sa.ForeignKey("roles.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("whitelist", sa.Text(), nullable=True),
        sa.Column("blacklist", sa.Text(), nullable=True),
        sa.Column("refusal_message", sa.Text(), nullable=True),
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
    )

    op.create_table(
        "role_skill_assignments",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("role_id", UUID(as_uuid=True), sa.ForeignKey("roles.id"), nullable=False),
        sa.Column("skill_id", UUID(as_uuid=True), sa.ForeignKey("skills.id"), nullable=True),
        sa.Column(
            "skill_group_id", UUID(as_uuid=True), sa.ForeignKey("skill_groups.id"), nullable=True
        ),
        sa.Column("grant_type", sa.Text(), nullable=False),
        sa.Column("granted_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "(skill_id IS NULL AND skill_group_id IS NOT NULL)"
            " OR (skill_id IS NOT NULL AND skill_group_id IS NULL)",
            name="ck_role_skill_assignments_exactly_one_target",
        ),
        sa.CheckConstraint(
            "grant_type IN ('grant', 'deny')",
            name="ck_role_skill_assignments_grant_type",
        ),
    )
    op.create_index(
        "uq_role_skill_assignments_role_skill",
        "role_skill_assignments",
        ["role_id", "skill_id"],
        unique=True,
        postgresql_where=sa.text("skill_id IS NOT NULL"),
    )
    op.create_index(
        "uq_role_skill_assignments_role_group",
        "role_skill_assignments",
        ["role_id", "skill_group_id"],
        unique=True,
        postgresql_where=sa.text("skill_group_id IS NOT NULL"),
    )

    op.add_column("users", sa.Column("role_id", UUID(as_uuid=True), nullable=True))
    op.execute(
        "UPDATE users SET role_id = r.id FROM roles r "
        "WHERE r.name = CASE WHEN users.role = 'admin' THEN 'admin' ELSE 'employee' END"
    )
    # Legacy code identifies the dev-bypass seed ROLE as whichever role the
    # sso_subject='dev:bypass' user points at (and hides/freezes it), so the
    # seed user gets its own 'dev-admin' row — never the real 'admin' one.
    op.execute(
        "UPDATE users SET role_id = r.id FROM roles r "
        f"WHERE r.name = '{_DEV_SEED_ROLE}' AND users.sso_subject = '{_DEV_SSO_SUBJECT}'"
    )
    op.alter_column("users", "role_id", nullable=False)
    op.create_foreign_key("users_role_id_fkey", "users", "roles", ["role_id"], ["id"])

    op.drop_constraint("ck_users_role", "users", type_="check")
    op.drop_column("users", "role")
