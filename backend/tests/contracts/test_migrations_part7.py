"""Migration contract tests, part 7 of 8 (split from test_migrations.py)."""

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.tests.fixtures.migration_contracts import (
    _insert_persona,
    _insert_persona_skill,
    _insert_provider_and_model,
    _insert_role_and_user,
    _insert_skill_group,
    _insert_skill_head,
    _insert_user,
    _mcp_servers_check_names,
    _persona_server_rows,
)


def test_0097_fresh_deployment_defaults_tenant_config_to_local(migrated_db):
    """A tenant_config row inserted with no explicit auth_sources (fresh
    install, no oidc_issuer set) lands on 'local' via the column default."""

    db = migrated_db("0097")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        config_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO tenant_config (id, tenant_name, app_display_name) "
                    "VALUES (:id, 'Test', 'Test')"
                ),
                {"id": str(config_id)},
            )
            auth_sources = conn.execute(
                sqlalchemy.text("SELECT auth_sources FROM tenant_config WHERE id = :id"),
                {"id": str(config_id)},
            ).scalar_one()
        assert auth_sources == "local"
    finally:
        engine.dispose()


def test_0097_downgrade_aborts_when_local_account_exists(migrated_db):
    """Downgrade must refuse to restore the plain NOT NULL sso_subject
    constraint when a local account (sso_subject IS NULL) actually exists."""
    from alembic import command

    db = migrated_db("0097")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        user_id = uuid.uuid4()
        role_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("INSERT INTO roles (id, name) VALUES (:id, :name)"),
                {"id": str(role_id), "name": f"role-{role_id}"},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO users (id, email, display_name, role_id, auth_source) "
                    "VALUES (:id, :email, 'Local Admin', :role_id, 'local')"
                ),
                {
                    "id": str(user_id),
                    "email": f"local-{user_id}@example.com",
                    "role_id": str(role_id),
                },
            )

        with pytest.raises(RuntimeError, match="Downgrade aborted"):
            command.downgrade(db.cfg, "0096")
    finally:
        engine.dispose()


def test_0097_migration_up_down_up_clean(migrated_db):
    """The common case — no local account exists yet — round-trips cleanly:
    up -> down (restores the plain NOT NULL sso_subject unique constraint,
    drops every new column/table) -> up again."""
    from alembic import command

    db = migrated_db("0096")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            _insert_role_and_user(conn)

        command.upgrade(db.cfg, "0097")
        command.downgrade(db.cfg, "0096")

        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("users")}
        assert "auth_source" not in columns
        assert "password_hash" not in columns
        assert "credential_version" not in columns
        assert "is_bootstrap_admin" not in columns
        unique_names = {c["name"] for c in inspector.get_unique_constraints("users")}
        assert "users_sso_subject_key" in unique_names
        assert "user_setup_tokens" not in inspector.get_table_names()
        tenant_columns = {c["name"] for c in inspector.get_columns("tenant_config")}
        assert "auth_sources" not in tenant_columns

        command.upgrade(db.cfg, "0097")
        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("users")}
        assert "auth_source" in columns
        assert "is_bootstrap_admin" in columns
        assert "user_setup_tokens" in inspector.get_table_names()
    finally:
        engine.dispose()


# ===========================================================================
# 0101 — message_attachments: storage_backend + object_key + nullable data.
# Downgrade's pre-flight guard:
# a non-postgres row (data IS NULL) must refuse the downgrade with a clear,
# actionable RuntimeError naming the row count — not a raw
# NotNullViolationError from the alter_column below it.
# ===========================================================================


def test_0101_downgrade_refuses_with_a_non_postgres_row_present(migrated_db):
    """A `filesystem`-backed row (data NULL, a real object_key — exactly
    the shape migration 0101's completed CHECK accepts) blocks the
    downgrade with ONE clear RuntimeError naming the blocking row count,
    not a bare NotNullViolationError traceback; deleting that row lets the
    downgrade proceed cleanly afterward."""
    from alembic import command

    db = migrated_db("0101")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = uuid.uuid4()
            conv_id = uuid.uuid4()
            message_id = uuid.uuid4()
            attachment_id = uuid.uuid4()
            role_id = uuid.uuid4()
            conn.execute(
                sqlalchemy.text("INSERT INTO roles (id, name) VALUES (:id, :name)"),
                {"id": str(role_id), "name": f"role-{role_id}"},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO users (id, email, display_name, sso_subject, role_id) "
                    "VALUES (:id, :email, :dn, :sub, :role_id)"
                ),
                {
                    "id": str(user_id),
                    "email": f"user-{user_id}@example.com",
                    "dn": "Test",
                    "sub": f"sub-{user_id}",
                    "role_id": str(role_id),
                },
            )
            conn.execute(
                sqlalchemy.text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
                {"id": str(conv_id), "u": str(user_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO messages (id, conversation_id, sequence, role, content) "
                    "VALUES (:id, :c, 1, 'user', :content)"
                ),
                {"id": str(message_id), "c": str(conv_id), "content": b"\x00"},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO message_attachments "
                    "(id, message_id, media_type, data, byte_size, storage_backend, object_key) "
                    "VALUES (:id, :m, 'image/png', NULL, 0, 'filesystem', 'fake/key')"
                ),
                {"id": str(attachment_id), "m": str(message_id)},
            )

        with pytest.raises(RuntimeError, match="1 row"):
            command.downgrade(db.cfg, "0100")

        # Nothing was touched by the refused downgrade — still at 0101,
        # the row and its schema both intact.
        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT storage_backend, data FROM message_attachments WHERE id = :id"
                ),
                {"id": str(attachment_id)},
            ).one()
            assert row.storage_backend == "filesystem"
            assert row.data is None

        # Delete the blocking row — the downgrade now proceeds cleanly.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM message_attachments WHERE id = :id"),
                {"id": str(attachment_id)},
            )
        command.downgrade(db.cfg, "0100")

        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("message_attachments")}
        assert "storage_backend" not in columns
        assert "object_key" not in columns
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# skills.instructions + skills.routing_description (migration 0103)
# ---------------------------------------------------------------------------


def test_skill_instructions_routing_description_migration_round_trips(migrated_db):
    """Migration 0103: a skill that existed before it gets ``''`` in both new
    NOT NULL columns (so its prompt stays byte-identical); a new row may set
    them; downgrade drops both columns cleanly; re-upgrade works."""
    db = migrated_db("0102")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        group_id = uuid.uuid4()
        old_skill_id = uuid.uuid4()
        provider_id = uuid.uuid4()
        model_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_providers (id, name, base_url) "
                    "VALUES (:id, 'p-0103', 'https://example.com')"
                ),
                {"id": str(provider_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, 'm-0103', 'M 0103')"
                ),
                {"id": str(model_id), "p": str(provider_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO skill_groups (id, name, display_name, subagent_model_id) "
                    "VALUES (:id, 'g-0103', 'G 0103', :m)"
                ),
                {"id": str(group_id), "m": str(model_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO skills (id, name, display_name, group_id) "
                    "VALUES (:id, 'pre-0103', 'Pre 0103', :g)"
                ),
                {"id": str(old_skill_id), "g": str(group_id)},
            )

        command.upgrade(db.cfg, "0103")
        with engine.begin() as conn:
            row = conn.execute(
                sqlalchemy.text(
                    "SELECT instructions, routing_description FROM skills WHERE id = :id"
                ),
                {"id": str(old_skill_id)},
            ).one()
            assert (row.instructions, row.routing_description) == ("", "")
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO skills (id, name, display_name, group_id, instructions, "
                    "routing_description) VALUES (:id, 'post-0103', 'Post 0103', :g, "
                    "'Do the task.', 'Routes here.')"
                ),
                {"id": str(uuid.uuid4()), "g": str(group_id)},
            )
        inspector = sqlalchemy.inspect(engine)
        cols = {c["name"]: c for c in inspector.get_columns("skills")}
        assert cols["instructions"]["nullable"] is False
        assert cols["routing_description"]["nullable"] is False

        command.downgrade(db.cfg, "0102")
        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("skills")}
        assert "instructions" not in columns
        assert "routing_description" not in columns

        # 0117 drops routing_description again; up to 0116
        # both columns come back.
        command.upgrade(db.cfg, "0116")
        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("skills")}
        assert {"instructions", "routing_description"} <= columns
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# personas.prompt + user_personas (migration 0104)
# ---------------------------------------------------------------------------


def test_persona_prompt_user_personas_migration_round_trips(migrated_db):
    """Migration 0104: a persona that existed before it gets ``prompt = ''``
    (its subagent prompt stays byte-identical); ``user_personas`` is UNIQUE
    per (user, persona) and CASCADEs from BOTH parents; the two new admin
    action types pass the CHECK; downgrade drops the table and the column
    and restores the CHECK; re-upgrade works."""
    db = migrated_db("0103")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        provider_id, model_id = uuid.uuid4(), uuid.uuid4()
        role_id, group_id, group2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        persona_id, persona2_id = uuid.uuid4(), uuid.uuid4()
        user_id, user2_id = uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_providers (id, name, base_url) "
                    "VALUES (:id, 'p-0104', 'https://example.com')"
                ),
                {"id": str(provider_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, 'm-0104', 'M 0104')"
                ),
                {"id": str(model_id), "p": str(provider_id)},
            )
            conn.execute(
                sqlalchemy.text("INSERT INTO roles (id, name) VALUES (:id, 'r-0104')"),
                {"id": str(role_id)},
            )
            for gid, slug, pid, pname in (
                (group_id, "g-0104", persona_id, "Persona 0104"),
                (group2_id, "g2-0104", persona2_id, "Persona2 0104"),
            ):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO skill_groups (id, name, display_name, subagent_model_id) "
                        "VALUES (:id, :slug, :slug, :m)"
                    ),
                    {"id": str(gid), "slug": slug, "m": str(model_id)},
                )
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO personas (id, skill_group_id, name, model_id) "
                        "VALUES (:id, :g, :name, :m)"
                    ),
                    {"id": str(pid), "g": str(gid), "name": pname, "m": str(model_id)},
                )
            for uid, n in ((user_id, 1), (user2_id, 2)):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO users (id, email, display_name, sso_subject, role_id) "
                        "VALUES (:id, :email, :email, :sub, :r)"
                    ),
                    {
                        "id": str(uid),
                        "email": f"u{n}-0104@test.local",
                        "sub": f"sub-{n}-0104",
                        "r": str(role_id),
                    },
                )

        command.upgrade(db.cfg, "0104")
        insert_link = sqlalchemy.text(
            "INSERT INTO user_personas (id, user_id, persona_id) VALUES (:id, :u, :p)"
        )
        with engine.begin() as conn:
            prompt = conn.execute(
                sqlalchemy.text("SELECT prompt FROM personas WHERE id = :id"),
                {"id": str(persona_id)},
            ).scalar_one()
            assert prompt == ""
            for uid, pid in (
                (user_id, persona_id),
                (user2_id, persona_id),
                (user_id, persona2_id),
            ):
                conn.execute(insert_link, {"id": str(uuid.uuid4()), "u": str(uid), "p": str(pid)})
        # Both new action types pass the widened CHECK — inside a rolled-back
        # transaction, so the downgrade below (which restores the narrower
        # CHECK) never meets them; audit rows are append-only by design.
        with engine.connect() as conn:
            trans = conn.begin()
            for action in ("user_persona_connected", "user_persona_disconnected"):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
                        "VALUES (:id, :u, :a, 'confirmed')"
                    ),
                    {"id": str(uuid.uuid4()), "u": str(user_id), "a": action},
                )
            trans.rollback()

        # UNIQUE(user_id, persona_id).
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert_link, {"id": str(uuid.uuid4()), "u": str(user_id), "p": str(persona_id)}
            )

        def _links() -> set[tuple[str, str]]:
            with engine.begin() as conn:
                rows = conn.execute(
                    sqlalchemy.text("SELECT user_id::text, persona_id::text FROM user_personas")
                ).all()
            return {(r[0], r[1]) for r in rows}

        # Deleting a persona disconnects everyone connected to it.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM personas WHERE id = :id"), {"id": str(persona_id)}
            )
        assert _links() == {(str(user_id), str(persona2_id))}
        # Deleting a user drops their connections.
        with engine.begin() as conn:
            conn.execute(sqlalchemy.text("DELETE FROM users WHERE id = :id"), {"id": str(user_id)})
        assert _links() == set()

        inspector = sqlalchemy.inspect(engine)
        cols = {c["name"]: c for c in inspector.get_columns("personas")}
        assert cols["prompt"]["nullable"] is False
        index_names = {i["name"] for i in inspector.get_indexes("user_personas")}
        assert "ix_user_personas_persona_id" in index_names

        command.downgrade(db.cfg, "0103")
        inspector = sqlalchemy.inspect(engine)
        assert "user_personas" not in inspector.get_table_names()
        assert "prompt" not in {c["name"] for c in inspector.get_columns("personas")}
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
                    "VALUES (:id, :u, 'user_persona_connected', 'confirmed')"
                ),
                {"id": str(uuid.uuid4()), "u": str(user2_id)},
            )

        command.upgrade(db.cfg, "head")
        inspector = sqlalchemy.inspect(engine)
        assert "user_personas" in inspector.get_table_names()
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Security profiles (migration 0105)
# ---------------------------------------------------------------------------


def test_security_profiles_migration_round_trips(migrated_db):
    """Migration 0105: an existing user starts with no profile (no backfill);
    profile names are unique ignoring case and surrounding whitespace; each
    list table is UNIQUE per target and CHECKs ``effect``; deleting a server
    / skill drops its entries, deleting a profile drops its entries and
    un-assigns its users (SET NULL); the four new admin action types pass
    the CHECK; downgrade drops everything and restores the CHECK;
    re-upgrade works."""
    db = migrated_db("0104")

    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        provider_id, model_id = uuid.uuid4(), uuid.uuid4()
        role_id, group_id, skill_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        server_id, user_id = uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_providers (id, name, base_url) "
                    "VALUES (:id, 'p-0105', 'https://example.com')"
                ),
                {"id": str(provider_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, 'm-0105', 'M 0105')"
                ),
                {"id": str(model_id), "p": str(provider_id)},
            )
            conn.execute(
                sqlalchemy.text("INSERT INTO roles (id, name) VALUES (:id, 'r-0105')"),
                {"id": str(role_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO skill_groups (id, name, display_name, subagent_model_id) "
                    "VALUES (:id, 'g-0105', 'g-0105', :m)"
                ),
                {"id": str(group_id), "m": str(model_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO skills (id, name, display_name, group_id) "
                    "VALUES (:id, 's-0105', 'S 0105', :g)"
                ),
                {"id": str(skill_id), "g": str(group_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO mcp_servers (id, name, display_name, base_url) "
                    "VALUES (:id, 'srv-0105', 'Srv 0105', 'https://mcp.example.com')"
                ),
                {"id": str(server_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO users (id, email, display_name, sso_subject, role_id) "
                    "VALUES (:id, 'u-0105@test.local', 'U', 'sub-0105', :r)"
                ),
                {"id": str(user_id), "r": str(role_id)},
            )

        command.upgrade(db.cfg, "0105")
        profile_id = uuid.uuid4()
        with engine.begin() as conn:
            assigned = conn.execute(
                sqlalchemy.text("SELECT security_profile_id FROM users WHERE id = :id"),
                {"id": str(user_id)},
            ).scalar_one()
            assert assigned is None
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO security_profiles (id, name) VALUES (:id, 'Contractors')"
                ),
                {"id": str(profile_id)},
            )
            chat = conn.execute(
                sqlalchemy.text(
                    "SELECT chat_policy_override, chat_policy_enabled FROM security_profiles "
                    "WHERE id = :id"
                ),
                {"id": str(profile_id)},
            ).one()
            assert tuple(chat) == (False, False)
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO security_profile_servers (id, profile_id, mcp_server_id, effect) "
                    "VALUES (:id, :p, :s, 'allow')"
                ),
                {"id": str(uuid.uuid4()), "p": str(profile_id), "s": str(server_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO security_profile_tools "
                    "(id, profile_id, mcp_server_id, mcp_tool, effect) "
                    "VALUES (:id, :p, :s, 'delete_everything', 'deny')"
                ),
                {"id": str(uuid.uuid4()), "p": str(profile_id), "s": str(server_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO security_profile_skills (id, profile_id, skill_id, effect) "
                    "VALUES (:id, :p, :s, 'deny')"
                ),
                {"id": str(uuid.uuid4()), "p": str(profile_id), "s": str(skill_id)},
            )
            conn.execute(
                sqlalchemy.text("UPDATE users SET security_profile_id = :p WHERE id = :id"),
                {"p": str(profile_id), "id": str(user_id)},
            )

        # Name unique ignoring case and surrounding whitespace.
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO security_profiles (id, name) VALUES (:id, '  contractors ')"
                ),
                {"id": str(uuid.uuid4())},
            )
        # One entry per target, and effect is a closed set.
        for stmt, params in (
            (
                "INSERT INTO security_profile_servers (id, profile_id, mcp_server_id, effect) "
                "VALUES (:id, :p, :s, 'deny')",
                {"p": str(profile_id), "s": str(server_id)},
            ),
            (
                "INSERT INTO security_profile_tools "
                "(id, profile_id, mcp_server_id, mcp_tool, effect) "
                "VALUES (:id, :p, :s, 'delete_everything', 'allow')",
                {"p": str(profile_id), "s": str(server_id)},
            ),
            (
                "INSERT INTO security_profile_skills (id, profile_id, skill_id, effect) "
                "VALUES (:id, :p, :s, 'allow')",
                {"p": str(profile_id), "s": str(skill_id)},
            ),
            (
                "INSERT INTO security_profile_tools "
                "(id, profile_id, mcp_server_id, mcp_tool, effect) "
                "VALUES (:id, :p, :s, 'other_tool', 'grant')",
                {"p": str(profile_id), "s": str(server_id)},
            ),
        ):
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                conn.execute(sqlalchemy.text(stmt), {"id": str(uuid.uuid4()), **params})

        with engine.connect() as conn:
            trans = conn.begin()
            for action in (
                "security_profile_created",
                "security_profile_updated",
                "security_profile_deleted",
                "user_security_profile_changed",
            ):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
                        "VALUES (:id, :u, :a, 'confirmed')"
                    ),
                    {"id": str(uuid.uuid4()), "u": str(user_id), "a": action},
                )
            trans.rollback()

        def _count(table: str) -> int:
            with engine.begin() as conn:
                return conn.execute(sqlalchemy.text(f"SELECT count(*) FROM {table}")).scalar_one()

        # Deleting the skill drops its entry; the server's entries go with it.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM skills WHERE id = :id"), {"id": str(skill_id)}
            )
        assert _count("security_profile_skills") == 0
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM mcp_servers WHERE id = :id"), {"id": str(server_id)}
            )
        assert _count("security_profile_servers") == 0
        assert _count("security_profile_tools") == 0
        # Deleting the profile un-assigns its users.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM security_profiles WHERE id = :id"),
                {"id": str(profile_id)},
            )
            assigned = conn.execute(
                sqlalchemy.text("SELECT security_profile_id FROM users WHERE id = :id"),
                {"id": str(user_id)},
            ).scalar_one()
        assert assigned is None

        inspector = sqlalchemy.inspect(engine)
        assert "ix_users_security_profile_id" in {i["name"] for i in inspector.get_indexes("users")}

        command.downgrade(db.cfg, "0104")
        inspector = sqlalchemy.inspect(engine)
        tables = set(inspector.get_table_names())
        assert not tables & {
            "security_profiles",
            "security_profile_servers",
            "security_profile_tools",
            "security_profile_skills",
        }
        assert "security_profile_id" not in {c["name"] for c in inspector.get_columns("users")}
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
                    "VALUES (:id, :u, 'security_profile_created', 'confirmed')"
                ),
                {"id": str(uuid.uuid4()), "u": str(user_id)},
            )

        command.upgrade(db.cfg, "head")
        inspector = sqlalchemy.inspect(engine)
        assert "security_profiles" in inspector.get_table_names()
    finally:
        engine.dispose()


def test_security_profile_restrict_flags_migration_backfills_existing_allow_lists(migrated_db):
    """Migration 0106: a profile that already had a
    server / skill allow entry keeps its whitelist (flag backfilled true); a
    profile with only deny entries gets false; downgrade drops both
    columns; re-upgrade works."""
    db = migrated_db("0105")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        server_id, allow_p, deny_p = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO mcp_servers (id, name, display_name, base_url) "
                    "VALUES (:id, 'srv-0106', 'Srv', 'https://x')"
                ),
                {"id": str(server_id)},
            )
            for pid, name, effect in ((allow_p, "A 0106", "allow"), (deny_p, "D 0106", "deny")):
                conn.execute(
                    sqlalchemy.text("INSERT INTO security_profiles (id, name) VALUES (:id, :n)"),
                    {"id": str(pid), "n": name},
                )
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO security_profile_servers "
                        "(id, profile_id, mcp_server_id, effect) VALUES (:id, :p, :s, :e)"
                    ),
                    {"id": str(uuid.uuid4()), "p": str(pid), "s": str(server_id), "e": effect},
                )
        command.upgrade(db.cfg, "0106")
        with engine.begin() as conn:
            rows = dict(
                conn.execute(
                    sqlalchemy.text(
                        "SELECT name, (restrict_servers, restrict_skills)::text "
                        "FROM security_profiles"
                    )
                ).all()
            )
        assert rows == {"A 0106": "(t,f)", "D 0106": "(f,f)"}
        command.downgrade(db.cfg, "0105")
        cols = {c["name"] for c in sqlalchemy.inspect(engine).get_columns("security_profiles")}
        assert not cols & {"restrict_servers", "restrict_skills"}
        command.upgrade(db.cfg, "head")
    finally:
        engine.dispose()


def test_users_fixed_role_migration_prints_folded_accounts_and_round_trips(capsys, migrated_db):
    """Migration 0107: ``users.role`` is set from
    the former role's ``is_admin`` (true -> 'admin', else 'user'); every
    account whose former role was neither an admin role nor the seeded
    ``employee`` role is printed (email and former role name) before it
    becomes 'user'; ``users.role_id``, ``role_skill_assignments``,
    ``role_chat_policies`` and ``roles`` are dropped. Downgrade recreates
    the three tables empty of grants/policies with one ``roles`` row per
    value (``admin``, ``employee``) and repoints every user; a second
    upgrade then prints nothing (every user is on an admin or the employee
    role) and leaves the same roles."""
    db = migrated_db("0106")
    engine = sqlalchemy.create_engine(db.sync_url)
    roles = {
        "boss": True,  # a custom ADMIN role -> 'admin', not printed
        "dev-admin": True,  # the legacy dev-bypass seed role -> 'admin', not printed
        "employee": False,  # the seeded employee role -> 'user', not printed
        "contractor": False,  # a custom non-admin role -> 'user', PRINTED
        "auditor": False,  # another custom non-admin role -> 'user', PRINTED
    }
    users = {
        "boss@x.test": "boss",
        "emp@x.test": "employee",
        "c1@x.test": "contractor",
        "c2@x.test": "contractor",
        "aud@x.test": "auditor",
    }
    try:
        with engine.begin() as conn:
            role_ids = {}
            for name, is_admin in roles.items():
                role_ids[name] = uuid.uuid4()
                conn.execute(
                    sqlalchemy.text("INSERT INTO roles (id, name, is_admin) VALUES (:id, :n, :a)"),
                    {"id": str(role_ids[name]), "n": name, "a": is_admin},
                )
            for email, role_name in users.items():
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO users (id, email, display_name, role_id) "
                        "VALUES (:id, :e, 'U', :r)"
                    ),
                    {"id": str(uuid.uuid4()), "e": email, "r": str(role_ids[role_name])},
                )
            # The dev-bypass seed user (identified by sso_subject).
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO users (id, email, display_name, sso_subject, role_id) "
                    "VALUES (:id, 'dev@x.test', 'Dev', 'dev:bypass', :r)"
                ),
                {"id": str(uuid.uuid4()), "r": str(role_ids["dev-admin"])},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO role_chat_policies (id, role_id, enabled) VALUES (:id, :r, true)"
                ),
                {"id": str(uuid.uuid4()), "r": str(role_ids["contractor"])},
            )

        capsys.readouterr()
        command.upgrade(db.cfg, "0107")
        printed = capsys.readouterr().out
        assert "3 account(s)" in printed, printed
        for line in (
            "  aud@x.test (former role: auditor)",
            "  c1@x.test (former role: contractor)",
            "  c2@x.test (former role: contractor)",
        ):
            assert line in printed.splitlines(), printed
        assert "boss@x.test" not in printed and "emp@x.test" not in printed, printed

        with engine.begin() as conn:
            assert dict(conn.execute(sqlalchemy.text("SELECT email, role FROM users")).all()) == {
                "boss@x.test": "admin",
                "dev@x.test": "admin",
                "emp@x.test": "user",
                "c1@x.test": "user",
                "c2@x.test": "user",
                "aud@x.test": "user",
            }
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(sqlalchemy.text("UPDATE users SET role = 'owner'"))
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(sqlalchemy.text("UPDATE users SET role = NULL"))
        inspector = sqlalchemy.inspect(engine)
        tables = set(inspector.get_table_names())
        assert not tables & {"roles", "role_skill_assignments", "role_chat_policies"}
        assert "role_id" not in {c["name"] for c in inspector.get_columns("users")}

        command.downgrade(db.cfg, "0106")
        with engine.begin() as conn:
            assert set(conn.execute(sqlalchemy.text("SELECT name, is_admin FROM roles")).all()) == {
                ("admin", True),
                ("employee", False),
                ("dev-admin", True),
            }
            assert dict(
                conn.execute(
                    sqlalchemy.text(
                        "SELECT u.email, r.name FROM users u JOIN roles r ON r.id = u.role_id"
                    )
                ).all()
            ) == {
                "boss@x.test": "admin",
                "dev@x.test": "dev-admin",
                "emp@x.test": "employee",
                "c1@x.test": "employee",
                "c2@x.test": "employee",
                "aud@x.test": "employee",
            }
            # Legacy code treats whichever role the seed user
            # points at as the hidden dev-bypass seed role — it must never be
            # the real 'admin' row.
            seed_role_id, admin_role_id = conn.execute(
                sqlalchemy.text(
                    "SELECT (SELECT role_id FROM users WHERE sso_subject = 'dev:bypass'), "
                    "(SELECT id FROM roles WHERE name = 'admin')"
                )
            ).one()
            assert seed_role_id != admin_role_id
            for table in ("role_skill_assignments", "role_chat_policies"):
                count = conn.execute(sqlalchemy.text(f"SELECT count(*) FROM {table}")).scalar()
                assert count == 0, table
        assert "role" not in {c["name"] for c in sqlalchemy.inspect(engine).get_columns("users")}

        capsys.readouterr()
        command.upgrade(db.cfg, "head")
        assert "account(s)" not in capsys.readouterr().out
        with engine.begin() as conn:
            assert (
                dict(conn.execute(sqlalchemy.text("SELECT email, role FROM users")).all())[
                    "boss@x.test"
                ]
                == "admin"
            )
    finally:
        engine.dispose()


def test_users_fixed_role_downgrade_without_a_dev_seed_user_restores_exactly_two_roles(migrated_db):
    """Migration 0107 downgrade on a database with no dev-bypass seed user
    (production, or a dev DB whose seed was deleted) restores exactly
    ``admin`` and ``employee`` — no ``dev-admin`` row: a stray one would make legacy code's
    collision guard refuse the next
    dev sign-in, and leave an admin-rights role nobody holds."""
    db = migrated_db("0107")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            for email, role in (("a@x.test", "admin"), ("u@x.test", "user")):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO users (id, email, display_name, sso_subject, role) "
                        "VALUES (:id, :e, 'U', :s, :r)"
                    ),
                    {"id": str(uuid.uuid4()), "e": email, "s": f"sub-{email}", "r": role},
                )
        command.downgrade(db.cfg, "0106")
        with engine.begin() as conn:
            assert set(conn.execute(sqlalchemy.text("SELECT name, is_admin FROM roles")).all()) == {
                ("admin", True),
                ("employee", False),
            }
            assert dict(
                conn.execute(
                    sqlalchemy.text(
                        "SELECT u.email, r.name FROM users u JOIN roles r ON r.id = u.role_id"
                    )
                ).all()
            ) == {"a@x.test": "admin", "u@x.test": "employee"}
        command.upgrade(db.cfg, "head")
    finally:
        engine.dispose()


# ===========================================================================
# 0108 — skill groups dropped; personal skills move into private personas
#
# ===========================================================================


def test_drop_skill_groups_migration_moves_personal_skills_into_private_personas(
    capsys, migrated_db
):
    """Migration 0108: personas.enabled is copied from the backing group;
    every owner of a personal skill gets ONE private "My skills" persona
    (owner = them, connected to them, model/backup from the shared persona
    the skill was taught under, else from the skill's group) offering
    exactly their personal skills, which are detached from the shared
    persona they were taught under; a shared skill keeps its attachments;
    a skill no persona offers survives unattached; skill_groups and the
    group/owner/opt-in columns are gone. Downgrade reverses the data step
    (owner_user_id restored, private personas deleted) and recreates the
    dropped shapes empty; a second upgrade redoes the data step."""
    db = migrated_db("0107")
    engine = sqlalchemy.create_engine(db.sync_url)
    ids: dict[str, uuid.UUID] = {}
    try:
        with engine.begin() as conn:
            m_group1 = _insert_provider_and_model(conn)
            m_persona1 = _insert_provider_and_model(conn)
            m_group2 = _insert_provider_and_model(conn)
            m_backup = _insert_provider_and_model(conn)
            for key in ("u1", "u2", "u3"):
                ids[key] = _insert_role_and_user(conn)
            ids["g1"] = _insert_skill_group(conn, m_group1)
            ids["g2"] = _insert_skill_group(conn, m_group2, backup_model_id=m_backup)
            ids["g3"] = _insert_skill_group(conn, m_group1)
            conn.execute(
                sqlalchemy.text("UPDATE skill_groups SET enabled = false WHERE id = :g"),
                {"g": str(ids["g2"])},
            )
            ids["p1"] = _insert_persona(
                conn, skill_group_id=ids["g1"], name="Sales", model_id=m_persona1
            )
            ids["p2"] = _insert_persona(
                conn, skill_group_id=ids["g2"], name="Finance", model_id=m_group2
            )
            for key, group in (
                ("shared", "g1"),
                ("orphan", "g3"),
                ("ps1a", "g1"),
                ("ps1b", "g1"),
                ("ps2", "g2"),
            ):
                ids[key] = _insert_skill_head(conn, group_id=ids[group], name=key)
            for key, owner in (("ps1a", "u1"), ("ps1b", "u1"), ("ps2", "u2")):
                conn.execute(
                    sqlalchemy.text("UPDATE skills SET owner_user_id = :u WHERE id = :s"),
                    {"u": str(ids[owner]), "s": str(ids[key])},
                )
            # u1's personal skills were taught under (attached to) Sales;
            # u2's was never attached anywhere.
            for skill in ("shared", "ps1a", "ps1b"):
                _insert_persona_skill(conn, persona_id=ids["p1"], skill_id=ids[skill])
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO user_personas (id, user_id, persona_id) VALUES (:id, :u, :p)"
                ),
                {"id": str(uuid.uuid4()), "u": str(ids["u1"]), "p": str(ids["p1"])},
            )

        capsys.readouterr()
        command.upgrade(db.cfg, "0108")
        assert "into 2 private 'My skills' persona(s)" in capsys.readouterr().out

        def offers(conn) -> dict[str, set[str]]:
            rows = conn.execute(
                sqlalchemy.text(
                    "SELECT p.id::text, s.name FROM persona_skills ps "
                    "JOIN personas p ON p.id = ps.persona_id JOIN skills s ON s.id = ps.skill_id"
                )
            ).all()
            out: dict[str, set[str]] = {}
            for pid, sname in rows:
                out.setdefault(pid, set()).add(sname)
            return out

        with engine.begin() as conn:
            enabled = dict(
                conn.execute(
                    sqlalchemy.text(
                        "SELECT id::text, enabled FROM personas WHERE owner_user_id IS NULL"
                    )
                ).all()
            )
            assert enabled == {str(ids["p1"]): True, str(ids["p2"]): False}

            private = {
                row.owner_user_id: row
                for row in conn.execute(
                    sqlalchemy.text(
                        "SELECT id::text AS id, name, owner_user_id, model_id, backup_model_id, "
                        "enabled FROM personas WHERE owner_user_id IS NOT NULL"
                    )
                ).all()
            }
            assert set(private) == {ids["u1"], ids["u2"]}
            p_u1, p_u2 = private[ids["u1"]], private[ids["u2"]]
            assert p_u1.name == p_u2.name == "My skills"
            assert (p_u1.model_id, p_u1.backup_model_id) == (m_persona1, None)
            assert (p_u2.model_id, p_u2.backup_model_id) == (m_group2, m_backup)
            assert p_u1.enabled and p_u2.enabled

            offered = offers(conn)
            assert offered[p_u1.id] == {"ps1a", "ps1b"}
            assert offered[p_u2.id] == {"ps2"}
            assert offered[str(ids["p1"])] == {"shared"}
            assert "orphan" not in set().union(*offered.values())
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM skills WHERE name = 'orphan'")
                ).scalar_one()
                == 1
            )

            connections = set(
                conn.execute(
                    sqlalchemy.text("SELECT user_id, persona_id::text FROM user_personas")
                ).all()
            )
            assert connections == {
                (ids["u1"], str(ids["p1"])),
                (ids["u1"], p_u1.id),
                (ids["u2"], p_u2.id),
            }
        inspector = sqlalchemy.inspect(engine)
        assert "skill_groups" not in set(inspector.get_table_names())
        skill_cols = {c["name"] for c in inspector.get_columns("skills")}
        assert not skill_cols & {"group_id", "owner_user_id", "role_grant_opt_in"}
        assert "skill_group_id" not in {c["name"] for c in inspector.get_columns("personas")}

        command.downgrade(db.cfg, "0107")
        with engine.begin() as conn:
            owners = dict(
                conn.execute(sqlalchemy.text("SELECT name, owner_user_id FROM skills")).all()
            )
            assert owners == {
                "shared": None,
                "orphan": None,
                "ps1a": ids["u1"],
                "ps1b": ids["u1"],
                "ps2": ids["u2"],
            }
            assert (
                conn.execute(sqlalchemy.text("SELECT count(*) FROM skill_groups")).scalar_one() == 0
            )
            personas = set(
                conn.execute(sqlalchemy.text("SELECT name, skill_group_id FROM personas")).all()
            )
            assert personas == {("Sales", None), ("Finance", None)}
            # The table-wide name index is back.
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    _insert_persona(conn, skill_group_id=uuid.uuid4(), name=" sales ")
        persona_cols = {c["name"] for c in sqlalchemy.inspect(engine).get_columns("personas")}
        assert not persona_cols & {"owner_user_id", "enabled"}

        # After the downgrade no personal skill is attached to a persona
        # and none has a group: the regenerated private personas take the
        # workspace's Supervisor model, not NULL.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("UPDATE system_config SET supervisor_model_id = :m WHERE id = 1"),
                {"m": str(m_backup)},
            )

        capsys.readouterr()
        command.upgrade(db.cfg, "0138")  # last revision before private personas were retired
        assert "into 2 private 'My skills' persona(s)" in capsys.readouterr().out
        with engine.begin() as conn:
            models = set(
                conn.execute(
                    sqlalchemy.text("SELECT model_id FROM personas WHERE owner_user_id IS NOT NULL")
                ).scalars()
            )
            assert models == {m_backup}
            again = dict(
                conn.execute(
                    sqlalchemy.text(
                        "SELECT owner_user_id, count(ps.id) FROM personas p "
                        "JOIN persona_skills ps ON ps.persona_id = p.id "
                        "WHERE p.owner_user_id IS NOT NULL GROUP BY owner_user_id"
                    )
                ).all()
            )
            assert again == {ids["u1"]: 2, ids["u2"]: 1}
    finally:
        engine.dispose()


def test_drop_skill_groups_migration_without_personal_skills_prints_nothing(capsys, migrated_db):
    """Migration 0108 on a database with no personal skill creates no
    private persona and prints nothing."""
    db = migrated_db("0107")
    capsys.readouterr()
    command.upgrade(db.cfg, "0108")
    assert "private" not in capsys.readouterr().out
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM personas WHERE owner_user_id IS NOT NULL")
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0109 — security profiles lose their skill list (decision 2026-09-24)
# ---------------------------------------------------------------------------


def test_profiles_drop_skill_lists_migration_round_trips(migrated_db):
    """Migration 0109: ``security_profile_skills`` and
    ``security_profiles.restrict_skills`` are dropped while the profile, its
    server list and ``restrict_servers`` survive. Downgrade recreates both
    empty (``restrict_skills`` false, the effect CHECK and the per-profile
    uniqueness back); a second upgrade works."""
    db = migrated_db("0108")
    engine = sqlalchemy.create_engine(db.sync_url)
    profile_id, skill_id, server_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ids = {"p": str(profile_id), "s": str(skill_id), "srv": str(server_id)}
    try:
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO skills (id, name, display_name) VALUES (:s, 's-0109', 'S 0109')"
                ),
                ids,
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO mcp_servers (id, name, display_name, base_url) "
                    "VALUES (:srv, 'srv-0109', 'Srv', 'https://x')"
                ),
                ids,
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO security_profiles (id, name, restrict_servers, restrict_skills) "
                    "VALUES (:p, 'P 0109', true, true)"
                ),
                ids,
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO security_profile_servers (id, profile_id, mcp_server_id, effect) "
                    "VALUES (gen_random_uuid(), :p, :srv, 'allow')"
                ),
                ids,
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO security_profile_skills (id, profile_id, skill_id, effect) "
                    "VALUES (gen_random_uuid(), :p, :s, 'deny')"
                ),
                ids,
            )

        command.upgrade(db.cfg, "0109")
        inspector = sqlalchemy.inspect(engine)
        assert "security_profile_skills" not in inspector.get_table_names()
        cols = {c["name"] for c in inspector.get_columns("security_profiles")}
        assert "restrict_skills" not in cols and "restrict_servers" in cols
        with engine.begin() as conn:
            assert conn.execute(
                sqlalchemy.text("SELECT restrict_servers FROM security_profiles WHERE id = :p"),
                ids,
            ).scalar_one()
            assert (
                conn.execute(
                    sqlalchemy.text(
                        "SELECT count(*) FROM security_profile_servers WHERE profile_id = :p"
                    ),
                    ids,
                ).scalar_one()
                == 1
            )

        command.downgrade(db.cfg, "0108")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM security_profile_skills")
                ).scalar_one()
                == 0
            )
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT restrict_skills FROM security_profiles WHERE id = :p"),
                    ids,
                ).scalar_one()
                is False
            )
        insert = sqlalchemy.text(
            "INSERT INTO security_profile_skills (id, profile_id, skill_id, effect) "
            "VALUES (gen_random_uuid(), :p, :s, :e)"
        )
        with engine.begin() as conn:
            conn.execute(insert, {**ids, "e": "deny"})
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, {**ids, "e": "allow"})
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM security_profile_skills WHERE profile_id = :p"), ids
            )
            conn.execute(insert, {**ids, "e": "grant"})

        command.upgrade(db.cfg, "head")
        assert "security_profile_skills" not in sqlalchemy.inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_mcp_servers_auth_type_migration_maps_values_and_adds_check(migrated_db):
    """Migration 0110: ``bearer``/``api_key`` become
    ``static_api_key``; ``oauth2`` becomes ``oauth`` only with a complete
    OAuth config (authorize URL, token URL and client id all non-blank, and a
    client secret stored) and ``none`` otherwise — a partial config, a
    missing secret or a whitespace-only field; any other non-NULL value
    outside the closed set becomes ``none``; the three valid values and NULL
    are untouched; and ``ck_mcp_servers_auth_type`` then rejects anything
    else. Downgrade drops the CHECK and keeps the mapped data; a second
    upgrade works."""
    db = migrated_db("0109")
    engine = sqlalchemy.create_engine(db.sync_url)
    full_oauth = {
        "authorize": "https://idp.example.com/authorize",
        "token": "https://idp.example.com/token",
        "client": "client-id",
        # Any non-NULL bytea stands in for the pgcrypto-encrypted secret —
        # the migration only checks it is present.
        "secret": b"not-a-real-ciphertext",
    }
    no_oauth = {"authorize": None, "token": None, "client": None, "secret": None}
    # label -> (stored auth_type, OAuth config, expected auth_type after 0110)
    rows = {
        "bearer": ("bearer", no_oauth, "static_api_key"),
        "api_key": ("api_key", no_oauth, "static_api_key"),
        "oauth2 full config": ("oauth2", full_oauth, "oauth"),
        "oauth2 no config": ("oauth2", no_oauth, "none"),
        "oauth2 authorize url only": (
            "oauth2",
            {**no_oauth, "authorize": full_oauth["authorize"]},
            "none",
        ),
        "oauth2 empty client id": ("oauth2", {**full_oauth, "client": ""}, "none"),
        "oauth2 no client secret": ("oauth2", {**full_oauth, "secret": None}, "none"),
        "oauth2 null authorize url": ("oauth2", {**full_oauth, "authorize": None}, "none"),
        "oauth2 whitespace-only authorize url": (
            "oauth2",
            {**full_oauth, "authorize": " \t"},
            "none",
        ),
        "oauth2 whitespace-only token url": (
            "oauth2",
            {**full_oauth, "token": "   "},
            "none",
        ),
        "oauth2 whitespace-only client id": (
            "oauth2",
            {**full_oauth, "client": " \t\n"},
            "none",
        ),
        "free text": ("Some Free Text", no_oauth, "none"),
        "empty": ("", no_oauth, "none"),
        "none": ("none", no_oauth, "none"),
        "static_api_key": ("static_api_key", no_oauth, "static_api_key"),
        "oauth": ("oauth", no_oauth, "oauth"),
        "null": (None, no_oauth, None),
    }
    ids = {}
    select_one = sqlalchemy.text("SELECT auth_type FROM mcp_servers WHERE id = :id")
    try:
        with engine.begin() as conn:
            for i, (label, (value, oauth, _)) in enumerate(rows.items()):
                ids[label] = uuid.uuid4()
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO mcp_servers (id, name, display_name, base_url, auth_type, "
                        "oauth_authorize_url, oauth_token_url, oauth_client_id, "
                        "oauth_client_secret) "
                        "VALUES (:id, :name, 'S', 'https://x', :auth_type, "
                        ":authorize, :token, :client, :secret)"
                    ),
                    {
                        "id": str(ids[label]),
                        "name": f"srv-0110-{i}",
                        "auth_type": value,
                        **oauth,
                    },
                )

        command.upgrade(db.cfg, "0110")
        with engine.begin() as conn:
            for label, (_, _, after) in rows.items():
                got = conn.execute(select_one, {"id": str(ids[label])}).scalar_one()
                assert got == after, f"{label!r} -> {got!r}, expected {after!r}"
        checks = _mcp_servers_check_names(engine)
        assert "ck_mcp_servers_auth_type" in checks
        insert = sqlalchemy.text(
            "INSERT INTO mcp_servers (id, name, display_name, base_url, auth_type) "
            "VALUES (gen_random_uuid(), :name, 'S', 'https://x', :auth_type)"
        )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, {"name": "srv-0110-bad", "auth_type": "bearer"})

        command.downgrade(db.cfg, "0109")
        checks = _mcp_servers_check_names(engine)
        assert "ck_mcp_servers_auth_type" not in checks
        with engine.begin() as conn:
            assert (
                conn.execute(select_one, {"id": str(ids["bearer"])}).scalar_one()
                == "static_api_key"
            ), "downgrade keeps the mapped data"
            conn.execute(insert, {"name": "srv-0110-free", "auth_type": "bearer"})
            conn.execute(sqlalchemy.text("DELETE FROM mcp_servers WHERE name = 'srv-0110-free'"))

        command.upgrade(db.cfg, "head")
        checks = _mcp_servers_check_names(engine)
        assert "ck_mcp_servers_auth_type" in checks
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0111 — user_mcp_tool_views
# ---------------------------------------------------------------------------


def test_user_mcp_tool_views_migration_round_trip_and_credential_cascade(migrated_db):
    """Migration 0111: the table exists after upgrade; a view needs its
    credential row (composite FK to ``oauth_tokens``) and goes with it —
    deleting the credential, or the server (which cascades to the
    credential), deletes the view; downgrade drops the table; a second
    upgrade works."""
    db = migrated_db("0110")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "user_mcp_tool_views" not in sqlalchemy.inspect(engine).get_table_names()
        command.upgrade(db.cfg, "0111")
        inspector = sqlalchemy.inspect(engine)
        assert "user_mcp_tool_views" in inspector.get_table_names()
        columns = {c["name"]: c for c in inspector.get_columns("user_mcp_tool_views")}
        assert set(columns) == {"user_id", "mcp_server_id", "tool_names", "checked_at"}
        assert not columns["tool_names"]["nullable"]
        assert not columns["checked_at"]["nullable"]
        assert inspector.get_pk_constraint("user_mcp_tool_views")["constrained_columns"] == [
            "user_id",
            "mcp_server_id",
        ]
        [fk] = inspector.get_foreign_keys("user_mcp_tool_views")
        assert fk["referred_table"] == "oauth_tokens"
        assert fk["constrained_columns"] == ["user_id", "mcp_server_id"]
        assert fk["options"].get("ondelete") == "CASCADE"

        user_id, kept_server, gone_server = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        insert_view = sqlalchemy.text(
            "INSERT INTO user_mcp_tool_views (user_id, mcp_server_id, tool_names, checked_at) "
            "VALUES (:u, :s, ARRAY['read_rows'], now())"
        )
        count_views = sqlalchemy.text(
            "SELECT count(*) FROM user_mcp_tool_views WHERE mcp_server_id = :s"
        )
        with engine.begin() as conn:
            _insert_user(
                conn,
                id=str(user_id),
                email="view@example.com",
                display_name="V",
                sso_subject="sub-0111",
            )
            for i, sid in enumerate((kept_server, gone_server)):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO mcp_servers (id, name, display_name, base_url) "
                        "VALUES (:id, :name, 'S', 'https://x')"
                    ),
                    {"id": str(sid), "name": f"srv-0111-{i}"},
                )
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token) "
                        "VALUES (:u, :s, :t)"
                    ),
                    {"u": str(user_id), "s": str(sid), "t": b"ciphertext"},
                )
                conn.execute(insert_view, {"u": str(user_id), "s": str(sid)})

        # No credential row -> no view.
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert_view, {"u": str(uuid.uuid4()), "s": str(kept_server)})

        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM oauth_tokens WHERE mcp_server_id = :s"),
                {"s": str(kept_server)},
            )
            assert conn.execute(count_views, {"s": str(kept_server)}).scalar_one() == 0
            conn.execute(
                sqlalchemy.text("DELETE FROM mcp_servers WHERE id = :s"), {"s": str(gone_server)}
            )
            assert conn.execute(count_views, {"s": str(gone_server)}).scalar_one() == 0

        command.downgrade(db.cfg, "0110")
        assert "user_mcp_tool_views" not in sqlalchemy.inspect(engine).get_table_names()
        command.upgrade(db.cfg, "head")
        assert "user_mcp_tool_views" in sqlalchemy.inspect(engine).get_table_names()
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0112 — a per-user static MCP server holds no shared key
# ---------------------------------------------------------------------------


def test_per_user_mcp_servers_drop_shared_key_migration(migrated_db):
    """Migration 0112: every ``static_api_key`` + ``per_user`` row loses its
    stored key; shared static rows and rows of other auth types keep theirs.
    Downgrade is a no-op (the keys are not recoverable); a second upgrade
    works."""
    db = migrated_db("0111")
    engine = sqlalchemy.create_engine(db.sync_url)
    key = b"not-a-real-ciphertext"
    # label -> (auth_type, credential_scope, stored key, key expected after 0112)
    rows = {
        "per_user static with key": ("static_api_key", "per_user", key, None),
        "per_user static no key": ("static_api_key", "per_user", None, None),
        "shared static with key": ("static_api_key", "shared", key, key),
        "none with key": ("none", "shared", key, key),
        "oauth with key": ("oauth", "shared", key, key),
    }
    ids = {}
    select_key = sqlalchemy.text("SELECT static_api_key FROM mcp_servers WHERE id = :id")
    try:
        with engine.begin() as conn:
            for i, (label, (auth_type, scope, stored, _)) in enumerate(rows.items()):
                ids[label] = uuid.uuid4()
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO mcp_servers (id, name, display_name, base_url, auth_type, "
                        "credential_scope, static_api_key) "
                        "VALUES (:id, :name, 'S', 'https://x', :auth_type, :scope, :key)"
                    ),
                    {
                        "id": str(ids[label]),
                        "name": f"srv-0112-{i}",
                        "auth_type": auth_type,
                        "scope": scope,
                        "key": stored,
                    },
                )

        command.upgrade(db.cfg, "0112")
        with engine.begin() as conn:
            for label, (_, _, _, after) in rows.items():
                got = conn.execute(select_key, {"id": str(ids[label])}).scalar_one()
                got = bytes(got) if got is not None else None
                assert got == after, f"{label!r} -> {got!r}, expected {after!r}"

        command.downgrade(db.cfg, "0111")
        with engine.begin() as conn:
            assert (
                conn.execute(select_key, {"id": str(ids["per_user static with key"])}).scalar_one()
                is None
            ), "downgrade does not restore the cleared key"
        command.upgrade(db.cfg, "head")
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0113 — llm_providers.kind: an explicit, required provider kind
# ---------------------------------------------------------------------------


def test_llm_providers_kind_migration_backfills_from_the_name(migrated_db):
    """Migration 0113 backfills ``kind`` from each existing name with exactly
    ``sdk_for_provider_name``'s rule (case-insensitive; exactly
    ``anthropic``; contains ``google`` or exactly ``gemini``; else
    ``openai_compatible``), then makes it NOT NULL with a CHECK. Downgrade
    drops the column; a second upgrade works."""
    db = migrated_db("0112")
    engine = sqlalchemy.create_engine(db.sync_url)
    # name -> kind expected after 0113
    names = {
        "anthropic": "anthropic",
        "Anthropic": "anthropic",
        "ANTHROPIC": "anthropic",
        "Anthropic (prod)": "openai_compatible",
        " anthropic": "openai_compatible",
        "google": "google",
        "Google Vertex": "google",
        "my-GOOGLE-proxy": "google",
        "gemini": "google",
        "Gemini": "google",
        "gemini-proxy": "openai_compatible",
        "OpenAI": "openai_compatible",
        "e2e-mock-llm": "openai_compatible",
        "50%_off": "openai_compatible",
    }
    ids = {}
    select_kind = sqlalchemy.text("SELECT kind FROM llm_providers WHERE id = :id")
    try:
        with engine.begin() as conn:
            for name in names:
                ids[name] = uuid.uuid4()
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO llm_providers (id, name, base_url) "
                        "VALUES (:id, :name, 'https://example.com')"
                    ),
                    {"id": str(ids[name]), "name": name},
                )

        command.upgrade(db.cfg, "0113")
        with engine.begin() as conn:
            for name, expected in names.items():
                got = conn.execute(select_kind, {"id": str(ids[name])}).scalar_one()
                assert got == expected, f"{name!r} -> {got!r}, expected {expected!r}"
            nullable = conn.execute(
                sqlalchemy.text(
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_name = 'llm_providers' AND column_name = 'kind'"
                )
            ).scalar_one()
            assert nullable == "NO"
        for bad_insert in (
            "INSERT INTO llm_providers (id, name, base_url) VALUES (:id, 'p-nokind', 'u')",
            "INSERT INTO llm_providers (id, name, base_url, kind) "
            "VALUES (:id, 'p-azure', 'u', 'azure')",
        ):
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with engine.begin() as conn:
                    conn.execute(sqlalchemy.text(bad_insert), {"id": str(uuid.uuid4())})

        command.downgrade(db.cfg, "0112")
        with engine.begin() as conn:
            has_kind = conn.execute(
                sqlalchemy.text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = 'llm_providers' AND column_name = 'kind'"
                )
            ).first()
            assert has_kind is None
        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert conn.execute(select_kind, {"id": str(ids["Gemini"])}).scalar_one() == "google", (
                "a second upgrade backfills again"
            )
    finally:
        engine.dispose()


def test_persona_servers_migration_backfills_offered_skill_tools(migrated_db):
    """Migration 0114: every persona gets one row per server
    its offered skills (enabled or not) declare a tool on, the distinct tool
    names as an explicit sorted list — never NULL, never empty; a skill no
    persona offers and a tool-less skill add nothing. The backfill is
    idempotent, the table cascades from both parents and refuses an empty
    list, the action-type CHECK gains the three persona_server values.
    Downgrade drops the table; a second upgrade backfills again."""
    db = migrated_db("0113")
    engine = sqlalchemy.create_engine(db.sync_url)
    srv_a, srv_b, srv_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    s1, s2, s3, s4, s5 = (uuid.uuid4() for _ in range(5))
    p1, p2, p3, p4 = (uuid.uuid4() for _ in range(4))
    owner = uuid.uuid4()
    try:
        with engine.begin() as conn:
            for sid, name in ((srv_a, "a"), (srv_b, "b"), (srv_c, "c")):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO mcp_servers (id, name, display_name, base_url) "
                        "VALUES (:id, :n, :n, 'https://x')"
                    ),
                    {"id": str(sid), "n": f"srv-0114-{name}"},
                )
            for sk, enabled in ((s1, True), (s2, False), (s3, True), (s4, True), (s5, True)):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO skills (id, name, display_name, enabled) "
                        "VALUES (:id, :n, :n, :e)"
                    ),
                    {"id": str(sk), "n": f"s-0114-{sk}", "e": enabled},
                )
            # s1: a:t1, a:t2, b:x — s2 (disabled): a:t2 (overlap), a:t3 —
            # s3: c:only (offered by no persona) — s4: no tools —
            # s5: b:y (offered by the private persona).
            for sk, srv, tool in (
                (s1, srv_a, "t1"),
                (s1, srv_a, "t2"),
                (s1, srv_b, "x"),
                (s2, srv_a, "t2"),
                (s2, srv_a, "t3"),
                (s3, srv_c, "only"),
                (s5, srv_b, "y"),
            ):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO skill_tools (id, skill_id, mcp_server_id, mcp_tool) "
                        "VALUES (gen_random_uuid(), :sk, :srv, :t)"
                    ),
                    {"sk": str(sk), "srv": str(srv), "t": tool},
                )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO users (id, email, display_name, role) "
                    "VALUES (:id, 'owner-0114@test.local', 'Owner', 'user')"
                ),
                {"id": str(owner)},
            )
            for pid, name, owner_id in (
                (p1, "P1 0114", None),
                (p2, "P2 0114", None),
                (p3, "P3 0114", owner),
                (p4, "P4 0114", None),
            ):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO personas (id, name, owner_user_id) VALUES (:id, :n, :o)"
                    ),
                    {"id": str(pid), "n": name, "o": str(owner_id) if owner_id else None},
                )
            for pid, sk in ((p1, s1), (p1, s2), (p2, s4), (p3, s5), (p4, s1)):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO persona_skills (id, persona_id, skill_id) "
                        "VALUES (gen_random_uuid(), :p, :s)"
                    ),
                    {"p": str(pid), "s": str(sk)},
                )

        command.upgrade(db.cfg, "0114")
        expected = {
            (p1, srv_a): ["t1", "t2", "t3"],
            (p1, srv_b): ["x"],
            (p3, srv_b): ["y"],
            (p4, srv_a): ["t1", "t2"],
            (p4, srv_b): ["x"],
        }
        assert _persona_server_rows(engine) == expected

        # Idempotent: the backfill statement re-run adds and changes nothing.
        import importlib

        mig = importlib.import_module("backend.db.migrations.versions.0114_persona_servers")
        with engine.begin() as conn:
            conn.execute(sqlalchemy.text(mig._BACKFILL))
        assert _persona_server_rows(engine) == expected

        # Never an empty list.
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO persona_servers (persona_id, mcp_server_id, tool_names) "
                    "VALUES (:p, :s, '{}')"
                ),
                {"p": str(p2), "s": str(srv_c)},
            )
        # NULL (= follow the manifest) is allowed.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO persona_servers (persona_id, mcp_server_id, tool_names) "
                    "VALUES (:p, :s, NULL)"
                ),
                {"p": str(p2), "s": str(srv_c)},
            )
        # Both parents cascade (s3, the only skill declaring a tool on c,
        # goes first: skill_tools does not cascade from a server).
        with engine.begin() as conn:
            conn.execute(sqlalchemy.text("DELETE FROM skills WHERE id = :s"), {"s": str(s3)})
            conn.execute(
                sqlalchemy.text("DELETE FROM mcp_servers WHERE id = :s"), {"s": str(srv_c)}
            )
            conn.execute(sqlalchemy.text("DELETE FROM personas WHERE id = :p"), {"p": str(p4)})
        assert _persona_server_rows(engine) == {k: v for k, v in expected.items() if k[0] != p4}
        # The action-type CHECK accepts the new values, and the rows stay:
        # audit is append-only, so the downgrade must cope with them.
        insert_action = sqlalchemy.text(
            "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
            "VALUES (:id, :u, :a, 'confirmed')"
        )
        kept = uuid.uuid4()
        with engine.begin() as conn:
            for action in (
                "persona_server_attached",
                "persona_server_updated",
                "persona_server_detached",
            ):
                conn.execute(
                    insert_action,
                    {
                        "id": str(kept if action == "persona_server_attached" else uuid.uuid4()),
                        "u": str(owner),
                        "a": action,
                    },
                )

        # Downgrade succeeds with those rows present (old CHECK re-added NOT
        # VALID); the rows survive; a new persona_server_* row is refused.
        command.downgrade(db.cfg, "0113")
        assert "persona_servers" not in sqlalchemy.inspect(engine).get_table_names()
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT action_type FROM audit_admin_actions WHERE id = :id"),
                    {"id": str(kept)},
                ).scalar_one()
                == "persona_server_attached"
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "u": str(owner), "a": "persona_server_attached"},
            )
        command.upgrade(db.cfg, "0138")  # before 0139 deleted the private persona p3
        assert _persona_server_rows(engine) == {k: v for k, v in expected.items() if k[0] != p4}, (
            "a second upgrade backfills again"
        )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0115 — persona-direct tool calls: tool_selected, step skill_name NULL
# ---------------------------------------------------------------------------


def test_persona_tool_calls_migration_round_trips(migrated_db):
    """Migration 0115: the trace CHECK accepts
    ``tool_selected`` and a step row may carry a NULL ``skill_name`` (a
    persona-direct call has no skill). Both tables are append-only, so the
    downgrade keeps such rows and refuses new ones (``NOT VALID`` CHECKs);
    a second upgrade allows them again."""
    db = migrated_db("0115")
    engine = sqlalchemy.create_engine(db.sync_url)
    insert_trace = sqlalchemy.text(
        "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor) "
        "VALUES (:id, :e, 0, 'tool_selected', 'subagent')"
    )
    insert_step = sqlalchemy.text(
        "INSERT INTO audit_tool_call_steps (id, audit_tool_call_id, position, skill_name, "
        "skill_group, mcp_server, mcp_tool, status, response_summary, latency_ms) "
        "VALUES (:id, :e, :pos, NULL, 'Persona', 'srv', 'tool', 'success', 'ok', 1)"
    )
    kept_trace, kept_step = uuid.uuid4(), uuid.uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(insert_trace, {"id": str(kept_trace), "e": str(uuid.uuid4())})
            conn.execute(insert_step, {"id": str(kept_step), "e": str(uuid.uuid4()), "pos": 0})

        command.downgrade(db.cfg, "0114")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT event_type FROM audit_trace_events WHERE id = :id"),
                    {"id": str(kept_trace)},
                ).scalar_one()
                == "tool_selected"
            )
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT skill_name FROM audit_tool_call_steps WHERE id = :id"),
                    {"id": str(kept_step)},
                ).scalar_one()
                is None
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert_trace, {"id": str(uuid.uuid4()), "e": str(uuid.uuid4())})
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert_step, {"id": str(uuid.uuid4()), "e": str(uuid.uuid4()), "pos": 0})

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            conn.execute(insert_trace, {"id": str(uuid.uuid4()), "e": str(uuid.uuid4())})
            conn.execute(insert_step, {"id": str(uuid.uuid4()), "e": str(uuid.uuid4()), "pos": 0})
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0116 — automations.persona_tools: steps run as the offering persona
# ---------------------------------------------------------------------------


def test_automations_persona_tools_migration_defaults_existing_rows_false(migrated_db):
    """Migration 0116: ``automations.persona_tools`` is NOT
    NULL DEFAULT false — a blueprint that existed before the upgrade reads
    false (today's run, bit for bit), a new row without the column reads
    false, true is storable; the downgrade drops the column and a second
    upgrade restores it."""
    db = migrated_db("0115")
    engine = sqlalchemy.create_engine(db.sync_url)
    insert = sqlalchemy.text(
        "INSERT INTO automations (id, user_id, display_name) VALUES (:id, NULL, :n)"
    )
    before = uuid.uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(insert, {"id": str(before), "n": "Pre-0116 blueprint"})

        command.upgrade(db.cfg, "0116")
        with engine.begin() as conn:
            col = conn.execute(
                sqlalchemy.text(
                    "SELECT is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_name = 'automations' AND column_name = 'persona_tools'"
                )
            ).one()
            assert col.is_nullable == "NO"
            assert col.column_default == "false"
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT persona_tools FROM automations WHERE id = :id"),
                    {"id": str(before)},
                ).scalar_one()
                is False
            )
            fresh = uuid.uuid4()
            conn.execute(insert, {"id": str(fresh), "n": "Post-0116 blueprint"})
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT persona_tools FROM automations WHERE id = :id"),
                    {"id": str(fresh)},
                ).scalar_one()
                is False
            )
            conn.execute(
                sqlalchemy.text("UPDATE automations SET persona_tools = true WHERE id = :id"),
                {"id": str(fresh)},
            )

        command.downgrade(db.cfg, "0115")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text(
                        "SELECT count(*) FROM information_schema.columns "
                        "WHERE table_name = 'automations' AND column_name = 'persona_tools'"
                    )
                ).scalar_one()
                == 0
            )

        # Up to 0117 only: 0118 drops the column again.
        command.upgrade(db.cfg, "0117")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT persona_tools FROM automations WHERE id = :id"),
                    {"id": str(before)},
                ).scalar_one()
                is False
            )
    finally:
        engine.dispose()
