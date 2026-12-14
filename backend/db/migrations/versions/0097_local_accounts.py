"""Local accounts: schema for password-based login alongside SSO.

Revision ID: 0097
Revises: 0096
Create Date: 2026-09-06

Additive throughout — no existing column is dropped or narrowed, and every
new column is either backfilled or carries a safe default so existing rows
stay valid.

1. ``users.auth_source`` (TEXT NOT NULL, CHECK IN ('local', 'oidc')) — how a
   user's identity was established. Added with ``server_default='oidc'``,
   which the ADD COLUMN itself uses to backfill every pre-existing row
   (every user before this feature came through SSO) and stays in place
   afterwards as the column's permanent default, so a future SSO upsert
   that forgets to pass it explicitly still lands on the right value.

2. ``users.sso_subject`` becomes nullable, and its uniqueness moves from a
   plain column-level UNIQUE (which requires every row to have a value) to
   a partial unique index over non-NULL values only (``uq_users_sso_subject``)
   — a local account has no IdP subject at all, and two local accounts must
   not collide with each other OR with any SSO row on a NULL-equals-NULL
   technicality (Postgres's own UNIQUE semantics already treat NULL as
   distinct from every other NULL, but the partial index makes that explicit
   and self-documenting rather than relying on that default behaviour).

3. ``users.password_hash`` (TEXT, nullable) — argon2id hash; NULL for an
   oidc user or a local user who hasn't completed their setup link yet.

4. ``users.credential_version`` (INTEGER NOT NULL DEFAULT 1) — bumped by
   ``backend.services.auth_local`` on every password change. Paired with:

5. ``web_sessions.credential_version`` (INTEGER NOT NULL DEFAULT 1) — a
   SNAPSHOT of the user's credential_version at session-mint time.
   ``backend/auth/session.py::load_and_renew_session`` now compares this
   snapshot against the user's CURRENT credential_version on every request
   and rejects (and deletes) a session whose snapshot is stale — a password
   reset invalidates every other outstanding session immediately, not just
   after its idle/absolute timeout. Every session from before local accounts (and every SSO
   session forever, since nothing bumps an oidc user's credential_version)
   defaults to 1 on both sides, so this comparison is a no-op for them.

6. ``user_setup_tokens`` (new table) — single-use, hashed, expiring links
   used to set a local account's first password. See
   ``backend.db.models.identity.UserSetupToken``'s docstring for the
   single-use/invalidation shape.

7. ``tenant_config.auth_sources`` (TEXT NOT NULL, CHECK IN ('local', 'oidc',
   'both')) — which login method(s) the tenant accepts. Added with
   ``server_default='local'`` (a fresh install has no IdP wired up yet, so
   local-only is the correct out-of-the-box default — and it is what a
   NEW row inserted after this migration, with no explicit value, will
   get). For an EXISTING deployment's already-present row, that same
   ADD COLUMN default lands it on 'local' first; the explicit UPDATE below
   then promotes it to 'oidc' when the row already had ``oidc_issuer`` set
   at migration time — an existing OIDC-only deployment must not suddenly
   start accepting local logins for every user it silently gained a
   password_hash-less row for. A deployment with NEITHER oidc_issuer set
   NOR having configured anything yet correctly lands on 'local' either
   way (nothing to promote from). ``backend/db/seed.py::seed_tenant_config``
   mirrors this exact rule for a FRESH install's first-boot INSERT — the ADD COLUMN default above only ever applies to a
   row that already existed at migration time, so a brand-new installation
   needs the equivalent decision made in the seed itself.

8. ``users.is_bootstrap_admin`` (BOOLEAN NOT NULL DEFAULT false, partial
   unique index over TRUE rows) — amended into this migration (this branch is unmerged, so amending in place rather
   than adding a follow-up migration). Marks THE ONE local admin account
   that ``BOOTSTRAP_ADMIN_EMAIL`` / ``python -m backend.cli
   bootstrap-admin`` create or reuse — enforced in schema, not by
   convention, so a second bootstrap-admin mint under a different email is
   structurally impossible rather than merely refused by application code.
   Gates local login under ``tenant_config.auth_sources = oidc``: only this
   account may sign in locally in that mode (the OIDC-lockout recovery
   path) — see ``backend.services.auth_local``.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision = "0097"
down_revision = "0096"
branch_labels = None
depends_on = None

_USERS = "users"
_WEB_SESSIONS = "web_sessions"
_TENANT_CONFIG = "tenant_config"
_SETUP_TOKENS = "user_setup_tokens"

_OLD_SSO_SUBJECT_UNIQUE = "users_sso_subject_key"
_NEW_SSO_SUBJECT_INDEX = "uq_users_sso_subject"
_BOOTSTRAP_ADMIN_INDEX = "uq_users_is_bootstrap_admin"


def upgrade() -> None:
    # ---- users -------------------------------------------------------------
    op.add_column(
        _USERS,
        sa.Column(
            "auth_source",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'oidc'"),
        ),
    )
    op.create_check_constraint(
        "ck_users_auth_source",
        _USERS,
        "auth_source IN ('local', 'oidc')",
    )

    op.drop_constraint(_OLD_SSO_SUBJECT_UNIQUE, _USERS, type_="unique")
    op.alter_column(_USERS, "sso_subject", nullable=True)
    op.create_index(
        _NEW_SSO_SUBJECT_INDEX,
        _USERS,
        ["sso_subject"],
        unique=True,
        postgresql_where=sa.text("sso_subject IS NOT NULL"),
    )

    op.add_column(_USERS, sa.Column("password_hash", sa.Text(), nullable=True))
    op.add_column(
        _USERS,
        sa.Column("credential_version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        _USERS,
        sa.Column(
            "is_bootstrap_admin",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_index(
        _BOOTSTRAP_ADMIN_INDEX,
        _USERS,
        ["is_bootstrap_admin"],
        unique=True,
        postgresql_where=sa.text("is_bootstrap_admin"),
    )

    # ---- web_sessions --------------------------------------------------------
    op.add_column(
        _WEB_SESSIONS,
        sa.Column("credential_version", sa.Integer(), nullable=False, server_default="1"),
    )

    # ---- user_setup_tokens (new table) --------------------------------------
    op.create_table(
        _SETUP_TOKENS,
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.Text(), nullable=False, unique=True),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("used_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_user_setup_tokens_user_id",
        _SETUP_TOKENS,
        ["user_id"],
    )

    # ---- tenant_config -------------------------------------------------------
    op.add_column(
        _TENANT_CONFIG,
        sa.Column(
            "auth_sources",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'local'"),
        ),
    )
    op.create_check_constraint(
        "ck_tenant_config_auth_sources",
        _TENANT_CONFIG,
        "auth_sources IN ('local', 'oidc', 'both')",
    )
    # Existing deployment backfill: a row that already had oidc_issuer set
    # before this migration ran keeps OIDC-only behaviour rather than
    # silently gaining local login for every user.
    op.execute(f"UPDATE {_TENANT_CONFIG} SET auth_sources = 'oidc' WHERE oidc_issuer IS NOT NULL")


def downgrade() -> None:
    # Abort loudly if any local account actually exists — restoring the
    # plain NOT NULL sso_subject would either violate the constraint or
    # require fabricating a subject for a row that structurally has none.
    conn = op.get_bind()
    local_rows = conn.execute(
        sa.text(f"SELECT COUNT(*) FROM {_USERS} WHERE sso_subject IS NULL")
    ).scalar_one()
    if local_rows:
        raise RuntimeError(
            f"Downgrade aborted: {local_rows} users row(s) have sso_subject IS NULL "
            "(a local account, created after this migration ran). The original "
            "NOT NULL constraint on sso_subject cannot be restored without deleting "
            "those users or fabricating a subject for them — deactivate/remove them "
            "first if you truly need to downgrade."
        )

    op.drop_constraint("ck_tenant_config_auth_sources", _TENANT_CONFIG, type_="check")
    op.drop_column(_TENANT_CONFIG, "auth_sources")

    op.drop_index("ix_user_setup_tokens_user_id", table_name=_SETUP_TOKENS)
    op.drop_table(_SETUP_TOKENS)

    op.drop_column(_WEB_SESSIONS, "credential_version")

    op.drop_index(_BOOTSTRAP_ADMIN_INDEX, table_name=_USERS)
    op.drop_column(_USERS, "is_bootstrap_admin")

    op.drop_column(_USERS, "credential_version")
    op.drop_column(_USERS, "password_hash")

    op.drop_index(_NEW_SSO_SUBJECT_INDEX, table_name=_USERS)
    op.alter_column(_USERS, "sso_subject", nullable=False)
    op.create_unique_constraint(_OLD_SSO_SUBJECT_UNIQUE, _USERS, ["sso_subject"])

    op.drop_constraint("ck_users_auth_source", _USERS, type_="check")
    op.drop_column(_USERS, "auth_source")
