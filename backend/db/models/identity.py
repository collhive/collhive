import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from backend.db.base import Base
from backend.db.constants import (
    NOW,
    AuthSource,
    DetailLevel,
    SessionTransport,
    UserRole,
    sql_in,
)

_SESSION_ABSOLUTE_TTL_HOURS = 24
_SESSION_IDLE_TTL_HOURS = 12
_OIDC_PENDING_TTL_MINUTES = 5


class User(Base):
    """A CollHive identity.

    ``auth_source`` says how this row's identity was
    established — ``oidc`` (the SSO upsert path; every pre- row) or
    ``local`` (a local-account row: the bootstrap admin, or a future
    admin-created local account). ``sso_subject`` is nullable and unique
    only when non-NULL (a local row never has one) — see the partial unique
    index below and migration 0097's docstring.

    There is deliberately no separate ``is_active`` column even though
    one might be expected: ``active`` already exists and is already
    the sole gate every session-validation chokepoint enforces
    (``backend/auth/session.py::load_and_renew_session``, the native and
    dev-bypass paths). Adding a second, differently-named flag would create
    two competing "can this user authenticate" signals with no way to keep
    them in sync — local login reuses ``active`` instead.

    ``password_hash`` is NULL for an ``oidc`` user and for a ``local`` user
    who has not yet completed their one-time setup link. ``credential_version``
    is bumped by ``backend.services.auth_local`` whenever the password
    changes (setup or self-service change) — ``load_and_renew_session``
    compares a session's OWN snapshot of this value (``web_sessions.
    credential_version``) against the user's current value and rejects a
    stale session immediately, rather than waiting for its idle timeout.
    """

    __tablename__ = "users"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("auth_source", AuthSource),
            name="ck_users_auth_source",
        ),
        # The fixed two-value role
        # that replaced the ``roles`` table.
        sa.CheckConstraint(
            sql_in("role", UserRole),
            name="ck_users_role",
        ),
        sa.CheckConstraint(
            f"detail_level IS NULL OR {sql_in('detail_level', DetailLevel)}",
            name="ck_users_detail_level",
        ),
        # sso_subject is unique only among non-NULL values — a local-account
        # row (sso_subject IS NULL) never collides with another local row or
        # with any SSO row (migration 0097; replaces the old
        # unique=True column-level constraint, which required NOT NULL).
        sa.Index(
            "uq_users_sso_subject",
            "sso_subject",
            unique=True,
            postgresql_where=sa.text("sso_subject IS NOT NULL"),
        ),
        # Exactly one row may ever have is_bootstrap_admin = true (migration 0097 amendment) —
        # enforced in schema, not by convention, so "mint a second
        # bootstrap admin under a different email" is structurally
        # impossible rather than merely refused by application code.
        sa.Index(
            "uq_users_is_bootstrap_admin",
            "is_bootstrap_admin",
            unique=True,
            postgresql_where=sa.text("is_bootstrap_admin"),
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email = sa.Column(sa.Text, unique=True, nullable=False)
    display_name = sa.Column(sa.Text, nullable=False)
    sso_subject = sa.Column(sa.Text, nullable=True)
    # ``admin`` or ``user`` (``UserRole``) — which surfaces this user reaches;
    # grants nothing (migration 0107).
    role = sa.Column(sa.Text, nullable=False)
    active = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.text("true"))
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    last_seen_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # ---- Local accounts -----------------------------------
    auth_source = sa.Column(
        sa.Text,
        nullable=False,
        default=AuthSource.OIDC,
        server_default=sa.text(f"'{AuthSource.OIDC}'"),
    )
    password_hash = sa.Column(sa.Text, nullable=True)
    credential_version = sa.Column(sa.Integer, nullable=False, default=1, server_default="1")

    # THE bootstrap admin — at most one True row, ever (partial unique
    # index above; migration 0097 amendment). Set by
    # ``backend.services.auth_local.mint_bootstrap_admin``
    # (the BOOTSTRAP_ADMIN_EMAIL first-boot seed and the CLI both funnel
    # through it). Gates local login under ``tenant_config.auth_sources =
    # oidc`` — that mode allows ONLY this account to sign in locally, as
    # the OIDC-lockout recovery path; every other local user gets the same
    # generic 401 as a wrong password.
    is_bootstrap_admin = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )

    # ---- Admin Users surface (migration 0098) --------------
    # Distinct from `last_seen_at` (bumped on ANY authenticated request —
    # see `backend/services/me.py`): `last_login_at` is set ONLY at the
    # moment a session is actually minted — `backend.services.auth_local.
    # local_login` (every local sign-in) and `backend.services.auth_web.
    # upsert_sso_user` (every SSO sign-in, including the JIT-provisioning
    # first one). Nullable — NULL means "never signed in" (e.g. a
    # freshly admin-created local user who hasn't followed their setup
    # link yet). Surfaced on the admin Users page and assistant tools as "Last login".
    last_login_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)

    # ---- Security profile (migration 0105) -------
    # At most one per user; NULL = no profile = nothing narrowed (everything
    # the user's personas offer, on every MCP server and tool). Deleting a
    # profile un-assigns its users (SET NULL). See
    # backend/db/models/security_profiles.py.
    security_profile_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("security_profiles.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # ---- Debug grant (migration 0120) --------------------------
    # The ONLY gate on the stream-only debug payloads (``llm_request_payload``
    # / ``llm_response_payload``) on the chat and Admin Assistant
    # WebSockets — see ``backend.services.debug_gate``. Off for everyone by
    # default; set by an admin (``backend.services.admin_users.
    # set_debug_enabled``), and seeded on for the dev-bypass admin by
    # ``backend.auth.dev.get_or_create_dev_admin``.
    debug_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )

    # ---- Show usage (migration 0169; three boxes, 0200) ----
    # What the user is shown of their own answers' usage: the model names, the
    # tokens and the estimated cost, each an independent box (any combination).
    # Set by an admin (``backend.services.admin_users.set_usage_boxes``); a user
    # holding ``debug_enabled`` always sees all three. The server applies it
    # (``backend.services.usage_view``) before any frame or read leaves.
    usage_show_model = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    usage_show_tokens = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    usage_show_cost = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # ---- Answer detail level (migration 0213) ----
    # How technical this user's answers read (``DetailLevel``); NULL = not set. Set by an
    # admin (``backend.services.admin_users.set_detail_level``); the user's own value wins
    # over their groups' (``backend.services.effective_access``).
    detail_level = sa.Column(sa.Text, nullable=True)


class UserSetupToken(Base):
    """A single-use, hashed, expiring link to set a local account's first password.
    Minted by the bootstrap-admin seed/CLI today; a future
     admin-created-local-account flow would reuse this same table.

     Single-use: ``used_at`` is set (never deleted) the moment the token is
     consumed — kept as a row, not deleted, so ``POST /api/auth/local/setup``
     (the token travels in the BODY, not the URL)
     can tell "already used" apart from "never existed" if that distinction
     is ever needed, and so a replay attempt has something to log against.
     The raw token is never stored — only ``token_hash``
     (sha256 hex of the raw token), mirroring ``AutomationTriggerWebhook.
     secret_hash``'s posture on a caller-presented secret.

     Minting a NEW token for a user (bootstrap CLI re-run) does not delete a
     prior unused one — ``backend.services.auth_local`` invalidates it by
     setting ``used_at`` on every still-unused row for that user before
     inserting the new one, so at most one row per user is ever usable at a
     time without violating the append-mostly, single-use-per-row shape.
    """

    __tablename__ = "user_setup_tokens"
    __table_args__ = (
        # Matches migration 0097's op.create_index exactly (name + column) —
        # ORM/migration drift: without
        # this, `alembic revision --autogenerate` proposed dropping the
        # migration's own index because the model declared no matching one.
        sa.Index("ix_user_setup_tokens_user_id", "user_id"),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash = sa.Column(sa.Text, unique=True, nullable=False)
    expires_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False)
    used_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class WebSession(Base):
    """Active browser or native (bearer) session. UNLOGGED — purely operational state.

    transport='cookie' rows are the employee web app's browser sessions (HttpOnly cookie).
    transport='bearer' rows are native-app sessions (CollHive bearer token, sliding 30d /
    absolute 90d).
    """

    __tablename__ = "web_sessions"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("transport", SessionTransport),
            name="ck_web_sessions_transport",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    csrf_token = sa.Column(UUID(as_uuid=True), nullable=False, default=uuid.uuid4)
    transport = sa.Column(sa.Text, nullable=False, server_default="cookie")
    platform = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    last_active_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    absolute_expires_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False)
    # Snapshot of users.credential_version at mint time.
    # backend/auth/session.py::load_and_renew_session rejects a session
    # whose snapshot no longer matches the user's CURRENT credential_version
    # (bumped on password change) — the credential change invalidates every
    # other outstanding session immediately, rather than waiting for idle/
    # absolute expiry. SSO users' credential_version never changes, so this
    # is a no-op comparison for every earlier session.
    credential_version = sa.Column(sa.Integer, nullable=False, default=1, server_default="1")


class OidcPendingWeb(Base):
    """Short-lived OIDC PKCE state during the web/native login dance. UNLOGGED.

    return_url=NULL means web flow (cookie session, redirect to frontend).
    return_url=<scheme-url> means native flow (one-time code redirect).
    """

    __tablename__ = "oidc_pending_web"

    state = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    code_verifier = sa.Column(sa.Text, nullable=False)
    expires_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False)
    return_url = sa.Column(sa.Text, nullable=True)
    platform = sa.Column(sa.Text, nullable=True)


class NativeAuthCode(Base):
    """Single-use, short-TTL authorization code for native app auth handoff. UNLOGGED.

    Minted by the shared OIDC callback when the pending row has a return_url.
    Consumed (deleted) in a single atomic step by POST /api/auth/native/exchange.
    Deleted on exchange OR on expiry (reaper).
    """

    __tablename__ = "native_auth_codes"

    code = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    platform = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    expires_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False)
