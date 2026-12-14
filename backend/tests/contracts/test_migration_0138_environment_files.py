"""Migration 0138 — files in and out of execution-environment sandboxes.

Its own module (the 0130 / 0134 / 0135 / 0136 tests' reasoning: the shared
migration contract tests are appended to at the end of one file by every
migration). Fresh schema, the
assigned test database, a real up/down/up: the ``origin`` column and its
CHECK, the ``environment_session_files`` table, the reserved built-in tool
name (a declared tool already called ``import_attachment`` is renamed), and
the two trace event types.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text
_TRACE = (
    "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor) "
    "VALUES (gen_random_uuid(), gen_random_uuid(), 0, :e, 'environment')"
)


def _seed_environment_with_tool(conn, tool_name: str) -> tuple[uuid.UUID, uuid.UUID]:
    """A message with an attachment, and an environment declaring *tool_name*."""
    user_id, conversation_id, message_id, attachment_id = (uuid.uuid4() for _ in range(4))
    server_id = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO users (id, email, display_name, sso_subject, role) "
            "VALUES (:id, :e, 'U', :s, 'user')"
        ),
        {"id": user_id, "e": f"{user_id}@t.local", "s": f"sub-{user_id}"},
    )
    conn.execute(
        T("INSERT INTO conversations (id, user_id) VALUES (:c, :u)"),
        {"c": conversation_id, "u": user_id},
    )
    conn.execute(
        T(
            "INSERT INTO messages (id, conversation_id, sequence, role, content) "
            "VALUES (:m, :c, 1, 'user', '\\x00')"
        ),
        {"m": message_id, "c": conversation_id},
    )
    conn.execute(
        T(
            "INSERT INTO message_attachments (id, message_id, media_type, data, byte_size) "
            "VALUES (:a, :m, 'image/png', '\\x00', 1)"
        ),
        {"a": attachment_id, "m": message_id},
    )
    conn.execute(
        T(
            "INSERT INTO mcp_servers (id, name, display_name, kind) "
            "VALUES (:s, :n, 'Env', 'environment')"
        ),
        {"s": server_id, "n": f"env-{server_id}"},
    )
    conn.execute(
        T(
            "INSERT INTO execution_environments (id, base_image, packages, exec_tool_enabled) "
            "VALUES (:s, 'debian:bookworm-slim', '{}', false)"
        ),
        {"s": server_id},
    )
    conn.execute(
        T(
            "INSERT INTO environment_tools "
            "(id, environment_id, name, description, input_schema, argv_template, position) "
            "VALUES (gen_random_uuid(), :s, :n, 'd', '{\"type\": \"object\"}', '[\"x\"]'::jsonb, 0)"
        ),
        {"s": server_id, "n": tool_name},
    )
    return server_id, attachment_id


def test_0138_renames_a_shadowing_tool_to_a_free_name_and_rewrites_what_named_it(migrated_db):
    db = migrated_db("0137")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server_id, _ = _seed_environment_with_tool(conn, "import_attachment")
            # The obvious replacement name is taken in this environment.
            conn.execute(
                T(
                    "INSERT INTO environment_tools (id, environment_id, name, description, "
                    "input_schema, argv_template, position) VALUES (gen_random_uuid(), :s, "
                    "'declared_import_attachment', 'd', '{\"type\": \"object\"}', "
                    "'[\"x\"]'::jsonb, 1)"
                ),
                {"s": server_id},
            )
            persona_id = uuid.uuid4()
            conn.execute(
                T("INSERT INTO personas (id, name, enabled, prompt) VALUES (:p, :n, true, '')"),
                {"p": persona_id, "n": f"p-{persona_id}"},
            )
            conn.execute(
                T(
                    "INSERT INTO persona_servers (persona_id, mcp_server_id, tool_names) "
                    "VALUES (:p, :s, ARRAY['import_attachment', 'other'])"
                ),
                {"p": persona_id, "s": server_id},
            )
            profile_id = uuid.uuid4()
            conn.execute(
                T(
                    "INSERT INTO security_profiles (id, name, restrict_servers) "
                    "VALUES (:i, :n, false)"
                ),
                {"i": profile_id, "n": f"sp-{profile_id}"},
            )
            conn.execute(
                T(
                    "INSERT INTO security_profile_tools (id, profile_id, mcp_server_id, mcp_tool, "
                    "effect) VALUES (gen_random_uuid(), :p, :s, 'import_attachment', 'deny')"
                ),
                {"p": profile_id, "s": server_id},
            )

        command.upgrade(db.cfg, "0138")

        with engine.begin() as conn:
            names = sorted(
                conn.execute(
                    T("SELECT name FROM environment_tools WHERE environment_id = :s"),
                    {"s": server_id},
                ).scalars()
            )
            assert names == ["declared_import_attachment", "declared_import_attachment_2"]
            tool_names = conn.execute(
                T("SELECT tool_names FROM persona_servers WHERE persona_id = :p"),
                {"p": persona_id},
            ).scalar_one()
            assert sorted(tool_names) == ["declared_import_attachment_2", "other"]
            denied = conn.execute(
                T("SELECT mcp_tool FROM security_profile_tools WHERE profile_id = :p"),
                {"p": profile_id},
            ).scalar_one()
            assert denied == "declared_import_attachment_2"
        command.upgrade(db.cfg, "head")
    finally:
        engine.dispose()


def test_0138_up_down_up(migrated_db):
    db = migrated_db("0137")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            server_id, attachment_id = _seed_environment_with_tool(conn, "import_attachment")
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_audit_trace_events_event_type"):
            with engine.begin() as conn:
                conn.execute(T(_TRACE), {"e": "environment_file_in"})

        command.upgrade(db.cfg, "0138")

        with engine.begin() as conn:
            # Existing attachments are uploads.
            origin = conn.execute(
                T("SELECT origin FROM message_attachments WHERE id = :a"), {"a": attachment_id}
            ).scalar_one()
            assert origin == "upload"
            # A declared tool that would shadow the new built-in was renamed.
            names = (
                conn.execute(
                    T("SELECT name FROM environment_tools WHERE environment_id = :s"),
                    {"s": server_id},
                )
                .scalars()
                .all()
            )
            assert names == ["declared_import_attachment"]
            for event in ("environment_file_in", "environment_file_out", "llm_refused"):
                conn.execute(T(_TRACE), {"e": event})
        # The new FKs have partial indexes, and a conversation-scoped lookup can use them.
        with engine.begin() as conn:
            indexes = set(
                conn.execute(
                    T("SELECT indexname FROM pg_indexes WHERE tablename = 'message_attachments'")
                ).scalars()
            )
            assert {
                "ix_message_attachments_conversation",
                "ix_message_attachments_user",
                "ix_message_attachments_pending",
            } <= indexes
            conn.execute(T("SET LOCAL enable_seqscan = off"))
            for column in ("conversation_id", "user_id"):
                plan = "\n".join(
                    conn.execute(
                        T(
                            "EXPLAIN SELECT id FROM message_attachments "
                            f"WHERE {column} = gen_random_uuid()"
                        )
                    ).scalars()
                )
                assert "ix_message_attachments_" in plan and "Seq Scan" not in plan, plan
        # The origin CHECK is closed.
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_message_attachments_origin"):
            with engine.begin() as conn:
                conn.execute(
                    T("UPDATE message_attachments SET origin = 'other' WHERE id = :a"),
                    {"a": attachment_id},
                )
        with engine.begin() as conn:
            conn.execute(
                T("UPDATE message_attachments SET origin = 'sandbox_output' WHERE id = :a"),
                {"a": attachment_id},
            )
        # The built-in name is reserved now.
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_environment_tools_name"):
            with engine.begin() as conn:
                conn.execute(
                    T("UPDATE environment_tools SET name = 'import_attachment' WHERE true")
                )
        # Pending uploads: a row with no message needs an owner, and the
        # downgrade removes them (the old shape cannot hold one).
        with engine.begin() as conn:
            user_id = conn.execute(T("SELECT id FROM users")).scalar_one()
            conn.execute(
                T(
                    "INSERT INTO message_attachments (id, media_type, data, byte_size, user_id) "
                    "VALUES (gen_random_uuid(), 'image/png', '\\x00', 1, :u)"
                ),
                {"u": user_id},
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_message_attachments_pending"):
            with engine.begin() as conn:
                conn.execute(
                    T(
                        "INSERT INTO message_attachments (id, media_type, data, byte_size) "
                        "VALUES (gen_random_uuid(), 'image/png', '\\x00', 1)"
                    )
                )
        # environment_session_files: a session's copy-ins, unique per path.
        with engine.begin() as conn:
            session_id = uuid.uuid4()
            user_id = conn.execute(T("SELECT id FROM users")).scalar_one()
            conn.execute(
                T(
                    "INSERT INTO environment_sessions (id, environment_id, conversation_id, "
                    "user_id, definition_hash, status) VALUES (:s, :e, "
                    "(SELECT id FROM conversations), :u, 'h', 'starting')"
                ),
                {"s": session_id, "e": server_id, "u": user_id},
            )
            conn.execute(
                T(
                    "INSERT INTO environment_session_files (session_id, attachment_id, path) "
                    "VALUES (:s, :a, '/work/in/a.dxf')"
                ),
                {"s": session_id, "a": attachment_id},
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    T(
                        "INSERT INTO environment_session_files (session_id, attachment_id, path)"
                        " VALUES (:s, :a, '/work/in/b.dxf')"
                    ),
                    {"s": session_id, "a": attachment_id},
                )
        # Deleting the attachment (its message) deletes the record: both FKs cascade.
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM messages"))
            left = conn.execute(T("SELECT count(*) FROM environment_session_files")).scalar_one()
            assert left == 0

        command.downgrade(db.cfg, "0137")

        with engine.begin() as conn:
            kept = conn.execute(
                T(
                    "SELECT count(*) FROM audit_trace_events "
                    "WHERE event_type LIKE 'environment_file_%'"
                )
            ).scalar_one()
            assert kept == 2  # append-only: the old CHECK is NOT VALID, the rows stay
            columns = (
                conn.execute(
                    T(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'message_attachments'"
                    )
                )
                .scalars()
                .all()
            )
            assert "origin" not in columns
            left = set(
                conn.execute(
                    T("SELECT indexname FROM pg_indexes WHERE tablename = 'message_attachments'")
                ).scalars()
            )
            assert not {i for i in left if i.startswith("ix_message_attachments_")} - {
                "ix_message_attachments_message_id"
            }
            assert "user_id" not in columns and "conversation_id" not in columns
            pending_left = conn.execute(
                T("SELECT count(*) FROM message_attachments WHERE media_type = 'image/png'")
            ).scalar_one()
            assert pending_left == 0  # the pending upload went with the downgrade
            tables = conn.execute(
                T("SELECT to_regclass('public.environment_session_files')")
            ).scalar_one()
            assert tables is None
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_audit_trace_events_event_type"):
            with engine.begin() as conn:
                conn.execute(T(_TRACE), {"e": "environment_file_out"})
        # The old name rule is back: import_attachment is an ordinary name again.
        with engine.begin() as conn:
            conn.execute(T("UPDATE environment_tools SET name = 'import_attachment' WHERE true"))

        command.upgrade(db.cfg, "head")
    finally:
        engine.dispose()
