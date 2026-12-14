"""Migration contract tests, part 8 of 8 (split from test_migrations.py)."""

import uuid

import pytest
import sqlalchemy
from alembic import command
from alembic.script import ScriptDirectory

from backend.tests.fixtures.migration_contracts import (
    _RETRY_COLUMNS,
    _has_column,
    _insert_persona,
    _insert_persona_skill,
    _insert_provider_and_model,
    _insert_role_and_user,
    _insert_role_user_and_automation,
    _insert_user,
    _load_0118,
)

# ---------------------------------------------------------------------------
# 0117 — drop skills.routing_description, folded into an empty description
# ---------------------------------------------------------------------------


def test_drop_routing_description_migration_folds_into_empty_description_only(migrated_db):
    """Migration 0117: before dropping the column, a skill
    whose ``description`` is empty (NULL, ``''`` or whitespace) and whose
    ``routing_description`` is not gets the routing text as its
    description; a skill with a description keeps it unchanged (its routing
    text is dropped); a skill with neither stays as it was. The column is
    gone afterwards; the downgrade restores it ``NOT NULL DEFAULT ''``,
    empty on every row (the folded text stays in ``description``); a
    second upgrade drops it again."""
    db = migrated_db("0116")
    engine = sqlalchemy.create_engine(db.sync_url)
    # (description before, routing_description, description expected after)
    cases = {
        "null-desc": (None, "Questions about invoices.", "Questions about invoices."),
        "empty-desc": ("", "Expense reports.", "Expense reports."),
        "blank-desc": ("   ", "Travel bookings.", "Travel bookings."),
        "has-desc": ("Admin wrote this.", "Routing text.", "Admin wrote this."),
        "neither": (None, "", None),
        "blank-routing": ("", "   ", ""),
        # Whitespace is tabs and newlines too, not only the
        # spaces ``btrim`` strips.
        "tab-newline-desc": ("  \t\n", "Payroll runs.", "Payroll runs."),
        "newline-routing": (None, " \n\t ", None),
    }
    ids = {name: uuid.uuid4() for name in cases}

    def _has_routing_column(conn) -> bool:
        return (
            conn.execute(
                sqlalchemy.text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'skills' AND column_name = 'routing_description'"
                )
            ).scalar_one()
            == 1
        )

    try:
        with engine.begin() as conn:
            for name, (desc, routing, _after) in cases.items():
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO skills (id, name, display_name, description, "
                        "routing_description) VALUES (:id, :n, :n, :d, :r)"
                    ),
                    {"id": str(ids[name]), "n": f"s-0117-{name}", "d": desc, "r": routing},
                )

        command.upgrade(db.cfg, "0117")
        with engine.begin() as conn:
            assert not _has_routing_column(conn)
            for name, (_desc, _routing, after) in cases.items():
                got = conn.execute(
                    sqlalchemy.text("SELECT description FROM skills WHERE id = :id"),
                    {"id": str(ids[name])},
                ).scalar_one()
                assert got == after, name

        command.downgrade(db.cfg, "0116")
        with engine.begin() as conn:
            assert _has_routing_column(conn)
            col = conn.execute(
                sqlalchemy.text(
                    "SELECT is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_name = 'skills' AND column_name = 'routing_description'"
                )
            ).one()
            assert col.is_nullable == "NO"
            assert col.column_default == "''::text"
            rows = conn.execute(
                sqlalchemy.text("SELECT name, description, routing_description FROM skills")
            ).all()
            assert {r.routing_description for r in rows} == {""}
            by_name = {r.name: r.description for r in rows}
            assert by_name["s-0117-null-desc"] == "Questions about invoices."

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert not _has_routing_column(conn)
    finally:
        engine.dispose()


def test_drop_persona_tools_migration_turns_admin_blueprints_on_then_drops_the_column(migrated_db):
    """Migration 0118: every admin blueprint (``user_id IS
    NULL``) — on or off at 0117 — is switched to persona runs and the column
    is dropped; an employee's own automation is untouched (its row stays,
    unchanged). The downgrade restores the column ``NOT NULL DEFAULT
    false`` with every admin blueprint ``true`` (the state the upgrade left
    them in) and employee automations ``false``; a second upgrade drops it
    again; ``alembic heads`` is one head.

    The seeded "Daily Digest" block's two texts are rewritten (and back on
    downgrade) only where they still equal the seed byte for byte — an
    admin-edited row is untouched."""
    db = migrated_db("0117")
    engine = sqlalchemy.create_engine(db.sync_url)
    owner = uuid.uuid4()
    rows = {
        "admin-off": (None, False),
        "admin-on": (None, True),
        "employee-off": (owner, False),
    }
    ids = {name: uuid.uuid4() for name in rows}

    def _has_column(conn) -> bool:
        return (
            conn.execute(
                sqlalchemy.text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'automations' AND column_name = 'persona_tools'"
                )
            ).scalar_one()
            == 1
        )

    m0118 = _load_0118()
    digest_seeded, digest_edited = uuid.uuid4(), uuid.uuid4()
    edited_description = m0118.OLD_DIGEST_DESCRIPTION + " (edited by an admin)"
    edited_prompt = "My own digest prompt: {focus}"

    def _digest(conn, block_id):
        return conn.execute(
            sqlalchemy.text(
                "SELECT description, config->>'prompt_template' AS prompt "
                "FROM automation_blocks WHERE id = :id"
            ),
            {"id": str(block_id)},
        ).one()

    try:
        with engine.begin() as conn:
            for block_id, desc, prompt in (
                (digest_seeded, m0118.OLD_DIGEST_DESCRIPTION, m0118.OLD_DIGEST_PROMPT),
                (digest_edited, edited_description, edited_prompt),
            ):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO automation_blocks (id, kind, subtype, display_name, "
                        "description, config, parameter_schema, max_autonomy, source) "
                        "VALUES (:id, 'action', 'ai_step', 'Daily Digest', :d, "
                        "jsonb_build_object('prompt_template', CAST(:p AS text)), '{}', "
                        "'read_only', 'free_prompt')"
                    ),
                    {"id": str(block_id), "d": desc, "p": prompt},
                )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:id, :e, 'Owner', :sub, 'user')"
                ),
                {"id": str(owner), "e": f"o-{owner}@t.local", "sub": f"sub-{owner}"},
            )
            for name, (user_id, flag) in rows.items():
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO automations (id, user_id, display_name, persona_tools) "
                        "VALUES (:id, :u, :n, :f)"
                    ),
                    {
                        "id": str(ids[name]),
                        "u": str(user_id) if user_id else None,
                        "n": f"a-0118-{name}",
                        "f": flag,
                    },
                )

        command.upgrade(db.cfg, "0118")
        with engine.begin() as conn:
            assert not _has_column(conn)
            kept = conn.execute(
                sqlalchemy.text(
                    "SELECT id, user_id FROM automations WHERE display_name LIKE 'a-0118-%'"
                )
            ).all()
            assert {str(r.id) for r in kept} == {str(i) for i in ids.values()}
            # The seeded Daily Digest row is rewritten to the new texts; an
            # admin-edited one is left exactly as it was.
            assert tuple(_digest(conn, digest_seeded)) == (
                m0118.NEW_DIGEST_DESCRIPTION,
                m0118.NEW_DIGEST_PROMPT,
            )
            assert tuple(_digest(conn, digest_edited)) == (edited_description, edited_prompt)

        command.downgrade(db.cfg, "0117")
        with engine.begin() as conn:
            assert _has_column(conn)
            col = conn.execute(
                sqlalchemy.text(
                    "SELECT is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_name = 'automations' AND column_name = 'persona_tools'"
                )
            ).one()
            assert col.is_nullable == "NO"
            assert col.column_default == "false"
            got = {
                str(r.id): r.persona_tools
                for r in conn.execute(
                    sqlalchemy.text(
                        "SELECT id, persona_tools FROM automations "
                        "WHERE display_name LIKE 'a-0118-%'"
                    )
                ).all()
            }
            assert got == {
                str(ids["admin-off"]): True,
                str(ids["admin-on"]): True,
                str(ids["employee-off"]): False,
            }
            assert tuple(_digest(conn, digest_seeded)) == (
                m0118.OLD_DIGEST_DESCRIPTION,
                m0118.OLD_DIGEST_PROMPT,
            )
            assert tuple(_digest(conn, digest_edited)) == (edited_description, edited_prompt)

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert not _has_column(conn)
        script = ScriptDirectory.from_config(db.cfg)
        assert len(script.get_heads()) == 1
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0119 — tool_call_deduplicated: the repeat-call guard's trace event
# ---------------------------------------------------------------------------


def test_tool_call_deduplicated_migration_round_trips(migrated_db):
    """Migration 0119: the trace CHECK accepts
    ``tool_call_deduplicated`` (and still rejects a bogus value).
    ``audit_trace_events`` is append-only, so the downgrade keeps such a row
    and refuses new ones (a ``NOT VALID`` CHECK); a second upgrade allows
    them again."""
    db = migrated_db("0118")
    engine = sqlalchemy.create_engine(db.sync_url)
    insert = sqlalchemy.text(
        "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor, payload) "
        "VALUES (:id, :e, 0, :t, 'subagent', '{}'::jsonb)"
    )
    try:
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert,
                {"id": str(uuid.uuid4()), "e": str(uuid.uuid4()), "t": "tool_call_deduplicated"},
            )

        command.upgrade(db.cfg, "0119")
        kept = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                insert, {"id": str(kept), "e": str(uuid.uuid4()), "t": "tool_call_deduplicated"}
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert, {"id": str(uuid.uuid4()), "e": str(uuid.uuid4()), "t": "not_a_real_event"}
            )

        command.downgrade(db.cfg, "0118")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT event_type FROM audit_trace_events WHERE id = :id"),
                    {"id": str(kept)},
                ).scalar_one()
                == "tool_call_deduplicated"
            )
            # Every value 0118 accepted is still accepted after the downgrade.
            conn.execute(
                insert, {"id": str(uuid.uuid4()), "e": str(uuid.uuid4()), "t": "tool_selected"}
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert,
                {"id": str(uuid.uuid4()), "e": str(uuid.uuid4()), "t": "tool_call_deduplicated"},
            )

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            conn.execute(
                insert,
                {"id": str(uuid.uuid4()), "e": str(uuid.uuid4()), "t": "tool_call_deduplicated"},
            )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0120 — users.debug_enabled + user_debug_enabled_changed
# ---------------------------------------------------------------------------


def test_user_debug_enabled_migration_round_trips(migrated_db):
    """Migration 0120: ``users.debug_enabled`` arrives NOT NULL
    default ``false`` — an existing row is backfilled ``false`` and a new row
    without the column gets ``false`` — and the admin-action CHECK accepts
    ``user_debug_enabled_changed``. The downgrade drops the column and keeps
    an existing (append-only) audit row while refusing new ones (a ``NOT
    VALID`` CHECK); a second upgrade restores both."""
    db = migrated_db("0119")
    engine = sqlalchemy.create_engine(db.sync_url)
    admin_id = uuid.uuid4()
    insert_action = sqlalchemy.text(
        "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
        "VALUES (:id, :a, :t, 'confirmed')"
    )
    try:
        with engine.begin() as conn:
            _insert_user(
                conn,
                id=admin_id,
                email="pre-0120@test.com",
                display_name="Pre 0120",
                sso_subject="sub-pre-0120",
            )
        with engine.connect() as conn:
            assert not _has_column(conn, "users", "debug_enabled")
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "a": str(admin_id), "t": "user_debug_enabled_changed"},
            )

        command.upgrade(db.cfg, "0120")
        with engine.begin() as conn:
            col = conn.execute(
                sqlalchemy.text(
                    "SELECT is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_name = 'users' AND column_name = 'debug_enabled'"
                )
            ).one()
            assert col.is_nullable == "NO"
            assert col.column_default == "false"
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT debug_enabled FROM users WHERE id = :id"),
                    {"id": str(admin_id)},
                ).scalar_one()
                is False
            )
            fresh = uuid.uuid4()
            _insert_user(
                conn,
                id=fresh,
                email="post-0120@test.com",
                display_name="Post 0120",
                sso_subject="sub-post-0120",
            )
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT debug_enabled FROM users WHERE id = :id"),
                    {"id": str(fresh)},
                ).scalar_one()
                is False
            )
        kept = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                insert_action,
                {"id": str(kept), "a": str(admin_id), "t": "user_debug_enabled_changed"},
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "a": str(admin_id), "t": "not_a_real_action"},
            )

        command.downgrade(db.cfg, "0119")
        with engine.connect() as conn:
            assert not _has_column(conn, "users", "debug_enabled")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT action_type FROM audit_admin_actions WHERE id = :id"),
                    {"id": str(kept)},
                ).scalar_one()
                == "user_debug_enabled_changed"
            )
            # Every value 0119 accepted is still accepted after the downgrade.
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "a": str(admin_id), "t": "persona_server_detached"},
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "a": str(admin_id), "t": "user_debug_enabled_changed"},
            )

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert _has_column(conn, "users", "debug_enabled")
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "a": str(admin_id), "t": "user_debug_enabled_changed"},
            )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0121 — turn_error: a chat turn's recorded error code
# ---------------------------------------------------------------------------


def test_turn_error_migration_round_trips(migrated_db):
    """Migration 0121: the trace CHECK accepts ``turn_error``
    (and still rejects a bogus value). ``audit_trace_events`` is
    append-only, so the downgrade keeps such a row and refuses new ones (a
    ``NOT VALID`` CHECK); a second upgrade allows them again."""
    db = migrated_db("0120")
    engine = sqlalchemy.create_engine(db.sync_url)
    insert = sqlalchemy.text(
        "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor, payload) "
        "VALUES (:id, :e, 0, :t, 'chat', '{\"code\": \"llm_transient\"}'::jsonb)"
    )

    def row(event_type: str, row_id: uuid.UUID | None = None) -> dict:
        return {"id": str(row_id or uuid.uuid4()), "e": str(uuid.uuid4()), "t": event_type}

    try:
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("turn_error"))

        command.upgrade(db.cfg, "0121")
        kept = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(insert, row("turn_error", kept))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("not_a_real_event"))

        command.downgrade(db.cfg, "0120")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT event_type FROM audit_trace_events WHERE id = :id"),
                    {"id": str(kept)},
                ).scalar_one()
                == "turn_error"
            )
            # Every value 0120 accepted is still accepted after the downgrade.
            conn.execute(insert, row("tool_call_deduplicated"))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("turn_error"))

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            conn.execute(insert, row("turn_error"))
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0122 — llm_stream_regenerated: a final answer regenerated after a drop
# ---------------------------------------------------------------------------


def test_llm_stream_regenerated_migration_round_trips(migrated_db):
    """Migration 0122: the trace CHECK accepts
    ``llm_stream_regenerated`` (and still rejects a bogus value).
    ``audit_trace_events`` is append-only, so the downgrade keeps such a row
    and refuses new ones (a ``NOT VALID`` CHECK); a second upgrade allows
    them again."""
    db = migrated_db("0121")
    engine = sqlalchemy.create_engine(db.sync_url)
    insert = sqlalchemy.text(
        "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor, payload) "
        "VALUES (:id, :e, 0, :t, 'subagent', '{\"model\": \"backup\"}'::jsonb)"
    )

    def row(event_type: str, row_id: uuid.UUID | None = None) -> dict:
        return {"id": str(row_id or uuid.uuid4()), "e": str(uuid.uuid4()), "t": event_type}

    try:
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("llm_stream_regenerated"))

        command.upgrade(db.cfg, "0122")
        kept = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(insert, row("llm_stream_regenerated", kept))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("not_a_real_event"))

        command.downgrade(db.cfg, "0121")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT event_type FROM audit_trace_events WHERE id = :id"),
                    {"id": str(kept)},
                ).scalar_one()
                == "llm_stream_regenerated"
            )
            # Every value 0121 accepted is still accepted after the downgrade.
            conn.execute(insert, row("turn_error"))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("llm_stream_regenerated"))

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            conn.execute(insert, row("llm_stream_regenerated"))
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0123 — model_chains + model_chain_members
# ---------------------------------------------------------------------------


def test_model_chains_migration_round_trips(migrated_db):
    """Migration 0123: both tables arrive with their
    keys — a case/whitespace-insensitive unique name, one model per chain,
    one model per position — both FKs cascade (a chain delete drops its
    members; a model delete removes it from the chain and keeps the chain),
    and the admin-action CHECK accepts the three ``model_chain_*`` values.
    The downgrade drops both tables and keeps an existing (append-only)
    audit row while refusing new ones (a ``NOT VALID`` CHECK); a second
    upgrade restores everything."""
    db = migrated_db("0122")
    engine = sqlalchemy.create_engine(db.sync_url)
    admin_id = uuid.uuid4()
    insert_action = sqlalchemy.text(
        "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
        "VALUES (:id, :a, :t, 'confirmed')"
    )

    def tables(conn) -> set[str]:
        return set(sqlalchemy.inspect(conn).get_table_names())

    try:
        with engine.begin() as conn:
            _insert_user(
                conn,
                id=admin_id,
                email="pre-0123@test.com",
                display_name="Pre 0123",
                sso_subject="sub-pre-0123",
            )
            assert not {"model_chains", "model_chain_members"} & tables(conn)
        for value in ("model_chain_created", "model_chain_updated", "model_chain_deleted"):
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                conn.execute(
                    insert_action, {"id": str(uuid.uuid4()), "a": str(admin_id), "t": value}
                )

        command.upgrade(db.cfg, "0123")
        provider_id, m1, m2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        chain_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_providers (id, name, kind, base_url) "
                    "VALUES (:id, 'p-0123', 'openai_compatible', 'https://x')"
                ),
                {"id": str(provider_id)},
            )
            for mid in (m1, m2):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                        "VALUES (:id, :p, :i, 'M')"
                    ),
                    {"id": str(mid), "p": str(provider_id), "i": f"m-{mid}"},
                )
            conn.execute(
                sqlalchemy.text("INSERT INTO model_chains (id, name) VALUES (:id, 'EU only')"),
                {"id": str(chain_id)},
            )
            for pos, mid in enumerate((m1, m2)):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO model_chain_members (chain_id, model_id, position) "
                        "VALUES (:c, :m, :p)"
                    ),
                    {"c": str(chain_id), "m": str(mid), "p": pos},
                )
            for value in ("model_chain_created", "model_chain_updated", "model_chain_deleted"):
                conn.execute(
                    insert_action, {"id": str(uuid.uuid4()), "a": str(admin_id), "t": value}
                )
        member = sqlalchemy.text(
            "INSERT INTO model_chain_members (chain_id, model_id, position) VALUES (:c, :m, :p)"
        )
        # The name is unique ignoring case and surrounding whitespace.
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO model_chains (id, name) VALUES (gen_random_uuid(), ' eu ONLY ')"
                )
            )
        # One model per chain; one model per position; no negative position.
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(member, {"c": str(chain_id), "m": str(m1), "p": 5})
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM model_chain_members WHERE model_id = :m"),
                {"m": str(m2)},
            )
            conn.execute(member, {"c": str(chain_id), "m": str(m2), "p": 0})
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM model_chain_members WHERE model_id = :m"),
                {"m": str(m2)},
            )
            conn.execute(member, {"c": str(chain_id), "m": str(m2), "p": -1})

        # Deleting a model removes it from the chain; the chain stays.
        with engine.begin() as conn:
            conn.execute(sqlalchemy.text("DELETE FROM llm_models WHERE id = :m"), {"m": str(m1)})
            rows = (
                conn.execute(
                    sqlalchemy.text("SELECT model_id FROM model_chain_members WHERE chain_id = :c"),
                    {"c": str(chain_id)},
                )
                .scalars()
                .all()
            )
            assert [str(r) for r in rows] == [str(m2)]
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM model_chains WHERE id = :c"),
                    {"c": str(chain_id)},
                ).scalar_one()
                == 1
            )
        # Deleting the chain drops its members, never the model.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("DELETE FROM model_chains WHERE id = :c"), {"c": str(chain_id)}
            )
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM model_chain_members")
                ).scalar_one()
                == 0
            )
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM llm_models WHERE id = :m"), {"m": str(m2)}
                ).scalar_one()
                == 1
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "a": str(admin_id), "t": "not_a_real_action"},
            )

        command.downgrade(db.cfg, "0122")
        with engine.begin() as conn:
            assert not {"model_chains", "model_chain_members"} & tables(conn)
            kept = conn.execute(
                sqlalchemy.text(
                    "SELECT count(*) FROM audit_admin_actions "
                    "WHERE action_type LIKE 'model_chain_%'"
                )
            ).scalar_one()
            assert kept == 3
            # Every value 0122 accepted is still accepted after the downgrade.
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "a": str(admin_id), "t": "user_debug_enabled_changed"},
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "a": str(admin_id), "t": "model_chain_created"},
            )

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert {"model_chains", "model_chain_members"} <= tables(conn)
            conn.execute(
                insert_action,
                {"id": str(uuid.uuid4()), "a": str(admin_id), "t": "model_chain_created"},
            )
    finally:
        engine.dispose()


def test_model_backup_lists_migration_moves_backups_and_round_trips(migrated_db):
    """Migration 0124: the three backup-entry tables
    arrive with their keys and CHECKs; today's single backups become
    one-entry lists (``system_config.supervisor_backup_model_id``
    the ``supervisor`` list, each ``personas.backup_model_id`` its persona's
    list) and both columns are dropped. A model delete cascades out of a
    list, a chain in use cannot be deleted (RESTRICT), an owner delete drops
    its list. The downgrade restores both columns from each list's FIRST
    entry when it is a model (a gap left by a model delete included; a
    leading chain is lost), drops the tables, and a second upgrade migrates
    the restored backups again."""
    db = migrated_db("0123")
    engine = sqlalchemy.create_engine(db.sync_url)
    new_tables = {"persona_backup_entries", "skill_backup_entries", "system_backup_entries"}

    def tables(conn) -> set[str]:
        return set(sqlalchemy.inspect(conn).get_table_names())

    def q(conn, sql: str, **params):
        return conn.execute(sqlalchemy.text(sql), {k: str(v) for k, v in params.items()})

    def entries(conn, table: str, owner: str) -> list[tuple]:
        return [
            (str(r[0]), r[1], str(r[2]) if r[2] else None, str(r[3]) if r[3] else None)
            for r in q(
                conn, f"SELECT {owner}, position, model_id, chain_id FROM {table} ORDER BY 1, 2"
            ).all()
        ]

    provider_id = uuid.uuid4()
    primary, backup, other, gone = (uuid.uuid4() for _ in range(4))
    p_with, p_without = uuid.uuid4(), uuid.uuid4()
    try:
        with engine.begin() as conn:
            q(
                conn,
                "INSERT INTO llm_providers (id, name, kind, base_url) "
                "VALUES (:id, 'p-0124', 'openai_compatible', 'https://x')",
                id=provider_id,
            )
            for mid in (primary, backup, other, gone):
                q(
                    conn,
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, :i, 'M')",
                    id=mid,
                    p=provider_id,
                    i=f"m-{mid}",
                )
            q(
                conn,
                "INSERT INTO system_config (id, platform_version, supervisor_model_id, "
                "supervisor_backup_model_id) VALUES (1, '1.0.0', :p, :b) "
                "ON CONFLICT (id) DO UPDATE SET supervisor_model_id = :p, "
                "supervisor_backup_model_id = :b",
                p=primary,
                b=backup,
            )
            q(
                conn,
                "INSERT INTO personas (id, name, model_id, backup_model_id) "
                "VALUES (:id, 'With', :p, :b)",
                id=p_with,
                p=primary,
                b=backup,
            )
            q(
                conn,
                "INSERT INTO personas (id, name, model_id) VALUES (:id, 'Without', :p)",
                id=p_without,
                p=primary,
            )
            assert not new_tables & tables(conn)

        command.upgrade(db.cfg, "0124")
        with engine.begin() as conn:
            assert new_tables <= tables(conn)
            assert not _has_column(conn, "personas", "backup_model_id")
            assert not _has_column(conn, "system_config", "supervisor_backup_model_id")
            # One-entry lists holding the old backup; nothing
            # for a persona that had none; no chain created.
            assert entries(conn, "system_backup_entries", "setting") == [
                ("supervisor", 0, str(backup), None)
            ]
            assert entries(conn, "persona_backup_entries", "persona_id") == [
                (str(p_with), 0, str(backup), None)
            ]
            assert q(conn, "SELECT count(*) FROM model_chains").scalar_one() == 0
            chain_id = uuid.uuid4()
            q(conn, "INSERT INTO model_chains (id, name) VALUES (:id, 'EU')", id=chain_id)
            skill_id = uuid.uuid4()
            q(
                conn,
                "INSERT INTO skills (id, name, display_name) VALUES (:id, 's-0124', 'S')",
                id=skill_id,
            )
            q(
                conn,
                "INSERT INTO skill_backup_entries (skill_id, position, chain_id) "
                "VALUES (:s, 0, :c)",
                s=skill_id,
                c=chain_id,
            )

        insert = (
            "INSERT INTO persona_backup_entries (persona_id, position, model_id, chain_id) "
            "VALUES (:p, :pos, :m, :c)"
        )

        def refused(sql: str, **params) -> None:
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                conn.execute(
                    sqlalchemy.text(sql),
                    {k: (str(v) if v is not None else None) for k, v in params.items()},
                )

        # Exactly one target; position >= 0 and unique per owner; a model
        # and a chain at most once per list; a known setting only.
        refused(insert, p=p_without, pos=0, m=other, c=chain_id)
        refused(insert, p=p_without, pos=0, m=None, c=None)
        refused(insert, p=p_without, pos=-1, m=other, c=None)
        refused(insert, p=p_with, pos=0, m=other, c=None)
        refused(insert, p=p_with, pos=1, m=backup, c=None)
        refused(
            "INSERT INTO system_backup_entries (setting, position, model_id) "
            "VALUES ('nope', 0, :m)",
            m=other,
        )
        with engine.begin() as conn:
            # p_without: [chain, other]; p_with: [backup, gone] — then
            # `gone` is deleted (cascade) and backup moves to a later spot.
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO persona_backup_entries (persona_id, position, chain_id) "
                    "VALUES (:p, 0, :c)"
                ),
                {"p": str(p_without), "c": str(chain_id)},
            )
            q(
                conn,
                "INSERT INTO persona_backup_entries (persona_id, position, model_id) "
                "VALUES (:p, 1, :m)",
                p=p_without,
                m=other,
            )
            q(
                conn,
                "UPDATE persona_backup_entries SET position = 5 WHERE persona_id = :p",
                p=p_with,
            )
            q(
                conn,
                "INSERT INTO persona_backup_entries (persona_id, position, model_id) "
                "VALUES (:p, 0, :m)",
                p=p_with,
                m=gone,
            )
            q(conn, "DELETE FROM llm_models WHERE id = :m", m=gone)
            assert entries(conn, "persona_backup_entries", "persona_id") == sorted(
                [
                    (str(p_with), 5, str(backup), None),
                    (str(p_without), 0, None, str(chain_id)),
                    (str(p_without), 1, str(other), None),
                ]
            )
        # A chain in use cannot be deleted (RESTRICT).
        refused("DELETE FROM model_chains WHERE id = :c", c=chain_id)
        # Deleting the skill drops its list (and frees the chain from it).
        with engine.begin() as conn:
            q(conn, "DELETE FROM skills WHERE id = :s", s=skill_id)
            assert entries(conn, "skill_backup_entries", "skill_id") == []

        command.downgrade(db.cfg, "0123")
        with engine.begin() as conn:
            assert not new_tables & tables(conn)
            backups = dict(q(conn, "SELECT id::text, backup_model_id::text FROM personas").all())
            # The first entry by position (5 — the gap at 0 came from the
            # cascade); a list that starts with a chain has no home.
            assert backups == {str(p_with): str(backup), str(p_without): None}
            assert q(
                conn, "SELECT supervisor_backup_model_id::text FROM system_config"
            ).scalar_one() == str(backup)
            # The original constraint names, ON DELETE SET NULL ('n'), as
            # before 0124.
            fks = dict(
                q(
                    conn,
                    "SELECT conname, confdeltype::text FROM pg_constraint WHERE conname IN "
                    "('fk_personas_backup_model_id', "
                    "'system_config_supervisor_backup_model_id_fkey')",
                ).all()
            )
            assert fks == {
                "fk_personas_backup_model_id": "n",
                "system_config_supervisor_backup_model_id_fkey": "n",
            }

        command.upgrade(db.cfg, "0124")
        with engine.begin() as conn:
            assert entries(conn, "persona_backup_entries", "persona_id") == [
                (str(p_with), 0, str(backup), None)
            ]
            assert entries(conn, "system_backup_entries", "setting") == [
                ("supervisor", 0, str(backup), None)
            ]
    finally:
        engine.dispose()


def test_model_backup_lists_migration_skips_dead_backups_so_the_pages_still_save(migrated_db):
    """Migration 0124: two legal pre-0124 states — a backup
    equal to its primary, and a backup with no primary — are NOT copied
    (both were dead at runtime and the new shared validation refuses them).
    After the upgrade, the exact PATCH steps that broke with a verbatim copy
    pass the shared service: Admin → Models resending the Supervisor's
    primary with the list it just read, and a persona update setting
    ``model_id``. (The service half of this test — the shared validation
    accepting those PATCHes — went with the ``primary_as_backup`` and
    ``needs_primary`` rules, migration 0166: the primary is now entry
    1 of the list, so there is no primary to repeat.)"""
    db = migrated_db("0123")
    engine = sqlalchemy.create_engine(db.sync_url)
    provider_id = uuid.uuid4()
    primary, other = uuid.uuid4(), uuid.uuid4()
    p_same, p_no_primary, p_kept = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    def q(conn, sql: str, **params):
        return conn.execute(
            sqlalchemy.text(sql), {k: (str(v) if v else None) for k, v in params.items()}
        )

    try:
        with engine.begin() as conn:
            q(
                conn,
                "INSERT INTO llm_providers (id, name, kind, base_url) "
                "VALUES (:id, 'p-dead', 'openai_compatible', 'https://x')",
                id=provider_id,
            )
            for mid in (primary, other):
                q(
                    conn,
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, :i, 'M')",
                    id=mid,
                    p=provider_id,
                    i=f"m-{mid}",
                )
            # The Supervisor's backup equal to its primary.
            q(
                conn,
                "INSERT INTO system_config (id, platform_version, supervisor_model_id, "
                "supervisor_backup_model_id) VALUES (1, '1.0.0', :p, :p) "
                "ON CONFLICT (id) DO UPDATE SET supervisor_model_id = :p, "
                "supervisor_backup_model_id = :p",
                p=primary,
            )
            insert = (
                "INSERT INTO personas (id, name, model_id, backup_model_id) "
                "VALUES (:id, :n, :m, :b)"
            )
            q(conn, insert, id=p_same, n="Same", m=primary, b=primary)
            q(conn, insert, id=p_no_primary, n="No primary", m=None, b=other)
            q(conn, insert, id=p_kept, n="Kept", m=primary, b=other)

        command.upgrade(db.cfg, "0124")
        with engine.begin() as conn:
            assert q(conn, "SELECT count(*) FROM system_backup_entries").scalar_one() == 0
            rows = q(
                conn, "SELECT persona_id::text, model_id::text FROM persona_backup_entries"
            ).all()
            assert [tuple(r) for r in rows] == [(str(p_kept), str(other))]
    finally:
        engine.dispose()


def test_model_lists_migration_moves_primaries_into_the_lists_and_round_trips(migrated_db):
    """Migration 0166: every primary model column becomes
    entry 1 of its owner's list and is dropped; the three entry tables are
    renamed; a list keeps its order; a legacy backup equal to its primary is
    dropped; a model in a list can no longer be deleted (RESTRICT). The
    downgrade puts the first MODEL entry back in the column (and out of the
    list), a first CHAIN entry puts the chain's first member in the column
    and stays in the list, the 0124 names and CASCADE come back, and a
    second upgrade reproduces the lists."""
    db = migrated_db("0165")
    engine = sqlalchemy.create_engine(db.sync_url)

    def q(conn, sql: str, **params):
        return conn.execute(
            sqlalchemy.text(sql),
            {k: (str(v) if v is not None else None) for k, v in params.items()},
        )

    def lst(conn, table: str, owner: str, key) -> list[str]:
        """The list's entries in stored order: model ids, ``chain:<id>`` for a chain."""
        rows = q(
            conn,
            f"SELECT model_id::text, chain_id::text FROM {table} "
            f"WHERE {owner} = :k ORDER BY position",
            k=key,
        ).all()
        return [m if m else f"chain:{c}" for m, c in rows]

    provider_id = uuid.uuid4()
    a, b, c, d = (uuid.uuid4() for _ in range(4))
    chain = uuid.uuid4()
    p1, p2, p3, p4 = (uuid.uuid4() for _ in range(4))
    s1, s2 = uuid.uuid4(), uuid.uuid4()
    try:
        with engine.begin() as conn:
            q(
                conn,
                "INSERT INTO llm_providers (id, name, kind, base_url) "
                "VALUES (:id, 'p-0166', 'openai_compatible', 'https://x')",
                id=provider_id,
            )
            for mid in (a, b, c, d):
                q(
                    conn,
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, :i, 'M')",
                    id=mid,
                    p=provider_id,
                    i=f"m-{mid}",
                )
            q(conn, "INSERT INTO model_chains (id, name) VALUES (:id, 'EU')", id=chain)
            for pos, m in enumerate((c, d)):
                q(
                    conn,
                    "INSERT INTO model_chain_members (chain_id, model_id, position) "
                    "VALUES (:c, :m, :pos)",
                    c=chain,
                    m=m,
                    pos=pos,
                )
            q(
                conn,
                "INSERT INTO system_config (id, platform_version, supervisor_model_id, "
                "admin_agent_model_id, guard_model_id) VALUES (1, '1.0.0', :a, :a, :b) "
                "ON CONFLICT (id) DO UPDATE SET supervisor_model_id = :a, "
                "admin_agent_model_id = :a, guard_model_id = :b, title_generator_model_id = NULL",
                a=a,
                b=b,
            )
            for pid, name, model in (
                (p1, "P1", a),
                (p2, "P2", b),
                (p3, "P3", None),
                (p4, "P4", None),
            ):
                q(
                    conn,
                    "INSERT INTO personas (id, name, model_id) VALUES (:id, :n, :m)",
                    id=pid,
                    n=name,
                    m=model,
                )
            for sid, model in ((s1, a), (s2, None)):
                q(
                    conn,
                    "INSERT INTO skills (id, name, display_name, subagent_model_id) "
                    "VALUES (:id, :n, 'S', :m)",
                    id=sid,
                    n=f"s-{sid}",
                    m=model,
                )
            ins = "INSERT INTO {t} ({o}, position, {k}) VALUES (:o, :pos, :v)"
            # p1: a gap at 0..2 (a model delete leaves them); p2: its own
            # primary listed as a backup (dead, dropped by the migration).
            for owner, pos, kind, v in (
                (p1, 3, "model_id", b),
                (p1, 4, "chain_id", chain),
                (p2, 0, "model_id", b),
                (p3, 0, "model_id", c),
                (p4, 0, "chain_id", chain),
            ):
                q(
                    conn,
                    ins.format(t="persona_backup_entries", o="persona_id", k=kind),
                    o=owner,
                    pos=pos,
                    v=v,
                )
            q(
                conn,
                ins.format(t="skill_backup_entries", o="skill_id", k="model_id"),
                o=s1,
                pos=0,
                v=d,
            )
            for setting, pos, kind, v in (
                ("supervisor", 0, "model_id", b),
                ("supervisor", 1, "chain_id", chain),
                ("guard", 0, "model_id", a),
            ):
                q(
                    conn,
                    ins.format(t="system_backup_entries", o="setting", k=kind),
                    o=setting,
                    pos=pos,
                    v=v,
                )

        command.upgrade(db.cfg, "0166")
        with engine.begin() as conn:
            names = set(sqlalchemy.inspect(conn).get_table_names())
            assert {"persona_model_entries", "skill_model_entries", "system_model_entries"} <= names
            assert not names & {
                "persona_backup_entries",
                "skill_backup_entries",
                "system_backup_entries",
            }
            assert not _has_column(conn, "personas", "model_id")
            assert not _has_column(conn, "skills", "subagent_model_id")
            for setting in ("supervisor", "admin_agent", "title_generator", "guard"):
                assert not _has_column(conn, "system_config", f"{setting}_model_id")
            # The primary is entry 1, the backups follow in their order.
            assert lst(conn, "persona_model_entries", "persona_id", p1) == [
                str(a),
                str(b),
                f"chain:{chain}",
            ]
            assert (
                q(
                    conn,
                    "SELECT min(position) FROM persona_model_entries WHERE persona_id = :p",
                    p=p1,
                ).scalar_one()
                == 0
            )
            assert lst(conn, "persona_model_entries", "persona_id", p2) == [str(b)]
            assert lst(conn, "persona_model_entries", "persona_id", p3) == [str(c)]
            assert lst(conn, "persona_model_entries", "persona_id", p4) == [f"chain:{chain}"]
            assert lst(conn, "skill_model_entries", "skill_id", s1) == [str(a), str(d)]
            assert lst(conn, "skill_model_entries", "skill_id", s2) == []
            assert lst(conn, "system_model_entries", "setting", "supervisor") == [
                str(a),
                str(b),
                f"chain:{chain}",
            ]
            assert lst(conn, "system_model_entries", "setting", "admin_agent") == [str(a)]
            assert lst(conn, "system_model_entries", "setting", "guard") == [str(b), str(a)]
            assert lst(conn, "system_model_entries", "setting", "title_generator") == []
            # The renamed constraints, and RESTRICT on the model.
            conn.execute(sqlalchemy.text("SELECT 1"))
            fks = dict(
                q(
                    conn,
                    "SELECT conname, confdeltype::text FROM pg_constraint WHERE conname IN "
                    "('persona_model_entries_model_id_fkey', 'skill_model_entries_chain_id_fkey', "
                    "'system_model_entries_model_id_fkey', 'ck_system_model_entries_setting')",
                ).all()
            )
            owner_fks = {
                r[0]
                for r in q(
                    conn,
                    "SELECT conname FROM pg_constraint WHERE contype = 'f' AND conrelid IN "
                    "('persona_model_entries'::regclass, 'skill_model_entries'::regclass)",
                ).all()
            }
            # The owner FKs follow the rename too.
            assert {
                "persona_model_entries_persona_id_fkey",
                "skill_model_entries_skill_id_fkey",
            } <= owner_fks
            assert not {n for n in owner_fks if "backup" in n}
            assert fks.get("persona_model_entries_model_id_fkey") == "r"
            assert fks.get("system_model_entries_model_id_fkey") == "r"
            assert fks.get("skill_model_entries_chain_id_fkey") == "r"
            assert "ck_system_model_entries_setting" in fks
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            q(conn, "DELETE FROM llm_models WHERE id = :m", m=a)

        command.downgrade(db.cfg, "0165")
        with engine.begin() as conn:
            assert "persona_backup_entries" in set(sqlalchemy.inspect(conn).get_table_names())
            models = dict(q(conn, "SELECT id::text, model_id::text FROM personas").all())
            # p1/p2/p3: the first model entry; p4 led with a chain: its first member.
            assert models == {str(p1): str(a), str(p2): str(b), str(p3): str(c), str(p4): str(c)}
            skills = dict(q(conn, "SELECT id::text, subagent_model_id::text FROM skills").all())
            assert skills == {str(s1): str(a), str(s2): None}
            row = q(
                conn,
                "SELECT supervisor_model_id::text, admin_agent_model_id::text, "
                "title_generator_model_id::text, guard_model_id::text FROM system_config",
            ).one()
            assert tuple(row) == (str(a), str(a), None, str(b))
            # A leading model leaves the list; a leading chain stays.
            assert lst(conn, "persona_backup_entries", "persona_id", p1) == [
                str(b),
                f"chain:{chain}",
            ]
            assert lst(conn, "persona_backup_entries", "persona_id", p2) == []
            assert lst(conn, "persona_backup_entries", "persona_id", p4) == [f"chain:{chain}"]
            assert lst(conn, "skill_backup_entries", "skill_id", s1) == [str(d)]
            assert lst(conn, "system_backup_entries", "setting", "supervisor") == [
                str(b),
                f"chain:{chain}",
            ]
            assert (
                q(
                    conn,
                    "SELECT min(position) FROM persona_backup_entries WHERE persona_id = :p",
                    p=p1,
                ).scalar_one()
                == 0
            )
            fks = dict(
                q(
                    conn,
                    "SELECT conname, confdeltype::text FROM pg_constraint WHERE conname IN "
                    "('persona_backup_entries_model_id_fkey', 'fk_personas_model_id', "
                    "'skills_subagent_model_id_fkey', 'system_config_guard_model_id_fkey', "
                    "'system_config_supervisor_model_id_fkey')",
                ).all()
            )
            owner_fks = {
                r[0]
                for r in q(
                    conn,
                    "SELECT conname FROM pg_constraint WHERE contype = 'f' AND conrelid IN "
                    "('persona_backup_entries'::regclass, 'skill_backup_entries'::regclass)",
                ).all()
            }
            assert {
                "persona_backup_entries_persona_id_fkey",
                "skill_backup_entries_skill_id_fkey",
            } <= owner_fks
            assert fks == {
                "persona_backup_entries_model_id_fkey": "c",
                "fk_personas_model_id": "n",
                "skills_subagent_model_id_fkey": "a",
                "system_config_guard_model_id_fkey": "n",
                "system_config_supervisor_model_id_fkey": "a",
            }

        command.upgrade(db.cfg, "0166")
        with engine.begin() as conn:
            assert lst(conn, "persona_model_entries", "persona_id", p1) == [
                str(a),
                str(b),
                f"chain:{chain}",
            ]
            # p4's primary was the chain's first member: it leads again, the
            # chain follows (the expansion dedupes the repeat).
            assert lst(conn, "persona_model_entries", "persona_id", p4) == [
                str(c),
                f"chain:{chain}",
            ]
            assert lst(conn, "system_model_entries", "setting", "guard") == [str(b), str(a)]
    finally:
        engine.dispose()


def test_llm_fallback_skipped_migration_round_trips(migrated_db):
    """Migration 0125: the trace CHECK accepts
    ``llm_fallback_skipped`` (and still rejects a bogus value).
    ``audit_trace_events`` is append-only, so the downgrade keeps such a row
    and refuses new ones (a ``NOT VALID`` CHECK); a second upgrade allows
    them again."""
    db = migrated_db("0124")
    engine = sqlalchemy.create_engine(db.sync_url)
    insert = sqlalchemy.text(
        "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor, payload) "
        "VALUES (:id, :e, 0, :t, 'subagent', '{\"model\": \"backup\"}'::jsonb)"
    )

    def row(event_type: str, row_id: uuid.UUID | None = None) -> dict:
        return {"id": str(row_id or uuid.uuid4()), "e": str(uuid.uuid4()), "t": event_type}

    try:
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("llm_fallback_skipped"))

        command.upgrade(db.cfg, "0125")
        kept = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(insert, row("llm_fallback_skipped", kept))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("not_a_real_event"))

        command.downgrade(db.cfg, "0124")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT event_type FROM audit_trace_events WHERE id = :id"),
                    {"id": str(kept)},
                ).scalar_one()
                == "llm_fallback_skipped"
            )
            # Every value 0124 accepted is still accepted after the downgrade.
            conn.execute(insert, row("llm_stream_regenerated"))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("llm_fallback_skipped"))

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            conn.execute(insert, row("llm_fallback_skipped"))
    finally:
        engine.dispose()


def test_mcp_oauth_discovery_migration_round_trips(migrated_db):
    """Migration 0126: the six ``mcp_servers`` OAuth discovery
    columns and ``oauth_consent_pending.pkce_code_verifier`` are added with
    defaults that keep an existing row's behaviour (``client_secret_post``, no
    PKCE, nothing discovered); both CHECKs refuse values outside their closed
    sets; the downgrade drops exactly those columns and keeps the row; a
    second upgrade restores them."""
    db = migrated_db("0125")
    engine = sqlalchemy.create_engine(db.sync_url)
    server_id = uuid.uuid4()
    new_columns = {
        "oauth_issuer",
        "oauth_resource",
        "oauth_discovered_at",
        "oauth_discovered_fields",
        "oauth_token_endpoint_auth_method",
        "oauth_pkce_s256",
    }
    try:
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO mcp_servers (id, name, display_name, base_url, auth_type,"
                    " oauth_client_id, oauth_authorize_url, oauth_token_url)"
                    " VALUES (:id, :n, 'Legacy', 'https://mcp.example.com', 'oauth', 'c',"
                    " 'https://idp.example.com/a', 'https://idp.example.com/t')"
                ),
                {"id": str(server_id), "n": f"legacy-{server_id.hex[:8]}"},
            )

        command.upgrade(db.cfg, "0126")
        with engine.begin() as conn:
            row = (
                conn.execute(
                    sqlalchemy.text(
                        "SELECT oauth_issuer, oauth_discovered_at, oauth_discovered_fields,"
                        " oauth_token_endpoint_auth_method, oauth_pkce_s256, oauth_client_id"
                        " FROM mcp_servers WHERE id = :id"
                    ),
                    {"id": str(server_id)},
                )
                .mappings()
                .one()
            )
        assert row["oauth_issuer"] is None
        assert row["oauth_discovered_at"] is None
        assert row["oauth_discovered_fields"] == []
        assert row["oauth_token_endpoint_auth_method"] == "client_secret_post"
        assert row["oauth_pkce_s256"] is False
        inspector = sqlalchemy.inspect(engine)
        assert "pkce_code_verifier" in {
            c["name"] for c in inspector.get_columns("oauth_consent_pending")
        }
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "UPDATE mcp_servers SET oauth_token_endpoint_auth_method = 'none',"
                    " oauth_discovered_fields = '{authorize_url,client_id}' WHERE id = :id"
                ),
                {"id": str(server_id)},
            )
        for bad in (
            "oauth_token_endpoint_auth_method = 'private_key_jwt'",
            "oauth_discovered_fields = '{authorize_url,secret}'",
        ):
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                conn.execute(
                    sqlalchemy.text(f"UPDATE mcp_servers SET {bad} WHERE id = :id"),  # noqa: S608
                    {"id": str(server_id)},
                )

        command.downgrade(db.cfg, "0125")
        inspector = sqlalchemy.inspect(engine)
        assert not new_columns & {c["name"] for c in inspector.get_columns("mcp_servers")}
        assert "pkce_code_verifier" not in {
            c["name"] for c in inspector.get_columns("oauth_consent_pending")
        }
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT oauth_client_id FROM mcp_servers WHERE id = :id"),
                    {"id": str(server_id)},
                ).scalar_one()
                == "c"
            )

        command.upgrade(db.cfg, "head")
        inspector = sqlalchemy.inspect(engine)
        assert new_columns <= {c["name"] for c in inspector.get_columns("mcp_servers")}
    finally:
        engine.dispose()


def test_0127_oauth_consent_claim_check_and_round_trip_with_a_refused_claim_row(migrated_db):
    """Migration 0127: the unclaimed-result
    columns are all set or all NULL; a ``consent_claim_refused`` audit row —
    append-only, never removable — does not block the downgrade (the narrower
    CHECK comes back NOT VALID, only new rows checked); re-upgrade is clean."""
    from alembic import command

    db = migrated_db("head")

    engine = sqlalchemy.create_engine(db.sync_url)
    new_columns = {"result_ciphertext", "claim_handle_sha256", "completed_at"}
    try:
        server_id = uuid.uuid4()
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO mcp_servers (id, display_name, base_url, auth_type)"
                    " VALUES (:id, 'S', 'https://mcp.example.com', 'oauth')"
                ),
                {"id": str(server_id)},
            )

        def pending(extra_cols: str = "", extra_vals: str = "") -> None:
            with engine.begin() as conn:
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO oauth_consent_pending"
                        " (state, user_id, mcp_server_id, original_request_context,"
                        f" expires_at{extra_cols})"
                        " VALUES (gen_random_uuid(), :u, :s, '{}'::jsonb,"
                        f" now() + interval '5 minutes'{extra_vals})"
                    ),
                    {"u": str(user_id), "s": str(server_id)},
                )

        # All NULL (in flight) and all set (awaiting the claim) are accepted.
        pending()
        pending(
            ", result_ciphertext, claim_handle_sha256, completed_at",
            ", pgp_sym_encrypt('{}', 'k'), 'h1', now()",
        )
        # Anything in between is refused.
        for cols, vals in (
            (", result_ciphertext", ", pgp_sym_encrypt('{}', 'k')"),
            (", claim_handle_sha256, completed_at", ", 'h2', now()"),
        ):
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                pending(cols, vals)

        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_oauth_events"
                    " (id, user_id, mcp_server_id, mcp_server_name, event_type, payload)"
                    " VALUES (gen_random_uuid(), :u, :s, 'S', 'consent_claim_refused',"
                    ' \'{"reason": "not_initiator"}\'::jsonb)'
                ),
                {"u": str(user_id), "s": str(server_id)},
            )

        command.downgrade(db.cfg, "0126")  # must not raise
        inspector = sqlalchemy.inspect(engine)
        assert not new_columns & {c["name"] for c in inspector.get_columns("oauth_consent_pending")}
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text(
                        "SELECT count(*) FROM audit_oauth_events"
                        " WHERE event_type = 'consent_claim_refused'"
                    )
                ).scalar_one()
                == 1
            )
        # The restored CHECK still refuses a NEW row of the dropped type.
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO audit_oauth_events"
                    " (id, user_id, mcp_server_id, mcp_server_name, event_type)"
                    " VALUES (gen_random_uuid(), :u, :s, 'S', 'consent_claim_refused')"
                ),
                {"u": str(user_id), "s": str(server_id)},
            )

        command.upgrade(db.cfg, "head")
        inspector = sqlalchemy.inspect(engine)
        assert new_columns <= {c["name"] for c in inspector.get_columns("oauth_consent_pending")}
    finally:
        engine.dispose()


def test_llm_step_models_migration_round_trips(migrated_db):
    """Migration 0128: the trace CHECK accepts
    ``llm_step_models`` (and still rejects a bogus value).
    ``audit_trace_events`` is append-only, so the downgrade keeps such a row
    and refuses new ones (a ``NOT VALID`` CHECK); a second upgrade allows
    them again."""
    db = migrated_db("0127")
    engine = sqlalchemy.create_engine(db.sync_url)
    insert = sqlalchemy.text(
        "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor, payload) "
        "VALUES (:id, :e, 0, :t, 'subagent', '{\"purpose\": \"tool_loop\"}'::jsonb)"
    )

    def row(event_type: str, row_id: uuid.UUID | None = None) -> dict:
        return {"id": str(row_id or uuid.uuid4()), "e": str(uuid.uuid4()), "t": event_type}

    try:
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("llm_step_models"))

        command.upgrade(db.cfg, "0128")
        kept = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(insert, row("llm_step_models", kept))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("not_a_real_event"))

        command.downgrade(db.cfg, "0127")
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT event_type FROM audit_trace_events WHERE id = :id"),
                    {"id": str(kept)},
                ).scalar_one()
                == "llm_step_models"
            )
            # Every value 0127 accepted is still accepted after the downgrade.
            conn.execute(insert, row("llm_fallback_skipped"))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert, row("llm_step_models"))

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            conn.execute(insert, row("llm_step_models"))
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0129 — per-persona tool-call limits + tool_limit_paused
# ---------------------------------------------------------------------------


def test_persona_tool_call_limits_migration_defaults_checks_and_round_trips(migrated_db):
    """Migration 0129: an EXISTING persona gets hard = 10 and
    soft = NULL; the CHECKs refuse a hard limit outside 1..50 and a soft
    limit that is not below the hard one; the trace CHECK accepts
    ``tool_limit_paused``. The downgrade drops both columns and keeps a
    ``tool_limit_paused`` row (append-only: a ``NOT VALID`` CHECK that
    refuses new ones); a second upgrade restores the defaults."""
    db = migrated_db("0128")
    engine = sqlalchemy.create_engine(db.sync_url)
    existing = uuid.uuid4()
    insert_trace = sqlalchemy.text(
        "INSERT INTO audit_trace_events (id, audit_event_id, sequence, event_type, actor, payload) "
        "VALUES (:id, :e, 0, :t, 'subagent', '{\"outcome\": \"stop\"}'::jsonb)"
    )

    def trace_row(event_type: str, row_id: uuid.UUID | None = None) -> dict:
        return {"id": str(row_id or uuid.uuid4()), "e": str(uuid.uuid4()), "t": event_type}

    def persona_insert(conn, *, hard: int | None, soft: int | None) -> None:
        cols = "id, name" + (", tool_call_hard_limit" if hard is not None else "")
        vals = ":id, :n" + (", :h" if hard is not None else "")
        conn.execute(
            sqlalchemy.text(
                f"INSERT INTO personas ({cols}, tool_call_soft_limit) VALUES ({vals}, :s)"
            ),
            {"id": str(uuid.uuid4()), "n": f"P-{uuid.uuid4().hex[:8]}", "h": hard, "s": soft},
        )

    try:
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text("INSERT INTO personas (id, name) VALUES (:id, 'Existing')"),
                {"id": str(existing)},
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert_trace, trace_row("tool_limit_paused"))

        command.upgrade(db.cfg, "0129")
        with engine.begin() as conn:
            hard, soft = conn.execute(
                sqlalchemy.text(
                    "SELECT tool_call_hard_limit, tool_call_soft_limit FROM personas WHERE id = :id"
                ),
                {"id": str(existing)},
            ).one()
        assert (hard, soft) == (10, None)

        # Accepted: the bounds themselves, and a soft limit just below the hard.
        with engine.begin() as conn:
            persona_insert(conn, hard=1, soft=None)
            persona_insert(conn, hard=50, soft=49)
            persona_insert(conn, hard=None, soft=9)  # default hard 10
        # Refused: outside 1..50, soft < 1, soft == hard, soft > hard.
        for hard_value, soft_value in [(0, None), (51, None), (10, 0), (10, 10), (5, 8)]:
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                persona_insert(conn, hard=hard_value, soft=soft_value)

        kept = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(insert_trace, trace_row("tool_limit_paused", kept))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert_trace, trace_row("not_a_real_event"))

        command.downgrade(db.cfg, "0128")
        inspector = sqlalchemy.inspect(engine)
        columns = {c["name"] for c in inspector.get_columns("personas")}
        assert not columns & {"tool_call_hard_limit", "tool_call_soft_limit"}
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT event_type FROM audit_trace_events WHERE id = :id"),
                    {"id": str(kept)},
                ).scalar_one()
                == "tool_limit_paused"
            )
            # Every value 0128 accepted is still accepted after the downgrade.
            conn.execute(insert_trace, trace_row("llm_step_models"))
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(insert_trace, trace_row("tool_limit_paused"))

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert conn.execute(
                sqlalchemy.text(
                    "SELECT tool_call_hard_limit, tool_call_soft_limit FROM personas WHERE id = :id"
                ),
                {"id": str(existing)},
            ).one() == (10, None)
            conn.execute(insert_trace, trace_row("tool_limit_paused"))
    finally:
        engine.dispose()


def test_llm_model_retry_policy_migration_defaults_checks_and_round_trips(migrated_db):
    """Migration 0131: an EXISTING model takes the defaults
    (3 retries, Retry-After honoured up to 120 s, exponential jitter, 5 s
    fixed wait); the CHECKs accept each bound and refuse one past it, and
    refuse an unknown wait strategy. The downgrade drops all five columns;
    a second upgrade restores the defaults on the surviving row."""
    db = migrated_db("0130")
    engine = sqlalchemy.create_engine(db.sync_url)
    provider_id = uuid.uuid4()
    existing = uuid.uuid4()
    select_retry = sqlalchemy.text(
        f"SELECT {', '.join(_RETRY_COLUMNS)} FROM llm_models WHERE id = :id"
    )
    defaults = (3, True, 120, "exponential_jitter", 5)

    def model_insert(conn, **overrides) -> None:
        cols = ["id", "provider_id", "model_identifier", "display_name", *overrides]
        params = {
            "id": str(uuid.uuid4()),
            "provider_id": str(provider_id),
            "model_identifier": f"m-{uuid.uuid4().hex[:8]}",
            "display_name": "M",
            **overrides,
        }
        conn.execute(
            sqlalchemy.text(
                f"INSERT INTO llm_models ({', '.join(cols)}) "
                f"VALUES ({', '.join(':' + c for c in cols)})"
            ),
            params,
        )

    try:
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_providers (id, name, kind, base_url) "
                    "VALUES (:id, 'p', 'openai_compatible', 'https://example.com')"
                ),
                {"id": str(provider_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, 'existing', 'Existing')"
                ),
                {"id": str(existing), "p": str(provider_id)},
            )

        command.upgrade(db.cfg, "0131")
        with engine.begin() as conn:
            assert tuple(conn.execute(select_retry, {"id": str(existing)}).one()) == defaults

        # Accepted: every bound, and both strategies.
        with engine.begin() as conn:
            model_insert(conn, max_retries=0)
            model_insert(conn, max_retries=20)
            model_insert(conn, retry_after_max_seconds=1)
            model_insert(conn, retry_after_max_seconds=3600)
            model_insert(conn, retry_fixed_wait_seconds=1, retry_wait_strategy="fixed")
            model_insert(conn, retry_fixed_wait_seconds=300)
            model_insert(conn, honor_retry_after=False)
        # Refused: one past each bound, and an unknown strategy.
        for refused in (
            {"max_retries": -1},
            {"max_retries": 21},
            {"retry_after_max_seconds": 0},
            {"retry_after_max_seconds": 3601},
            {"retry_fixed_wait_seconds": 0},
            {"retry_fixed_wait_seconds": 301},
            {"retry_wait_strategy": "linear"},
        ):
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                model_insert(conn, **refused)

        command.downgrade(db.cfg, "0130")
        columns = {c["name"] for c in sqlalchemy.inspect(engine).get_columns("llm_models")}
        assert not columns & set(_RETRY_COLUMNS)
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM llm_models WHERE id = :id"),
                    {"id": str(existing)},
                ).scalar_one()
                == 1
            )

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert tuple(conn.execute(select_retry, {"id": str(existing)}).one()) == defaults
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0139 — personal skills live on the persona they were taught on
# ---------------------------------------------------------------------------


def test_personal_skills_on_persona_migration_deletes_private_personas_and_their_skills(
    migrated_db,
):
    """Migration 0139: on a database seeded (at 0138) with private personas
    and the personal skills they offer, upgrade leaves NO private persona
    and NONE of their skills — with their dependents (``skill_tools``,
    ``persona_skills``, ``user_personas``) — plus an ``automation_blocks``
    row pinning one (``source_skill_id`` RESTRICT) with the ``automation_steps``
    using it; a ``required_skill_id`` goes NULL. Shared personas, shared
    skills and a block pinning a shared skill are untouched.
    ``personas.owner_user_id`` is gone and ``ix_personas_name_lower_unique``
    is plain unique again. The downgrade restores the schema (the deleted
    rows stay deleted); a second upgrade works."""
    db = migrated_db("0138")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            u1 = _insert_role_and_user(conn)
            u2 = _insert_role_and_user(conn)
            model_id = _insert_provider_and_model(conn)
            server = uuid.uuid4()
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO mcp_servers (id, name, display_name, base_url) "
                    "VALUES (:id, 'srv-0139', 'S', 'https://x')"
                ),
                {"id": str(server)},
            )
            shared_p, priv1, priv2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            for pid, name, owner in (
                (shared_p, "Sales", None),
                (priv1, "My skills", u1),
                (priv2, "My skills", u2),
            ):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO personas (id, name, model_id, owner_user_id) "
                        "VALUES (:id, :n, :m, :o)"
                    ),
                    {
                        "id": str(pid),
                        "n": name,
                        "m": str(model_id),
                        "o": str(owner) if owner else None,
                    },
                )
            skills = {k: uuid.uuid4() for k in ("shared", "ps1", "ps2")}
            for k, sid in skills.items():
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO skills (id, name, display_name) VALUES (:id, :n, :n)"
                    ),
                    {"id": str(sid), "n": k},
                )
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO skill_tools (id, skill_id, mcp_server_id, mcp_tool) "
                        "VALUES (gen_random_uuid(), :s, :srv, 't')"
                    ),
                    {"s": str(sid), "srv": str(server)},
                )
            for pid, k in ((shared_p, "shared"), (priv1, "ps1"), (priv2, "ps2")):
                _insert_persona_skill(conn, persona_id=pid, skill_id=skills[k])
            for uid, pid in ((u1, priv1), (u1, shared_p), (u2, priv2)):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO user_personas (id, user_id, persona_id) VALUES (:id, :u, :p)"
                    ),
                    {"id": str(uuid.uuid4()), "u": str(uid), "p": str(pid)},
                )
            # Blocks: one pinning a personal skill (+ a step using it), one
            # pinning the shared skill, one whose visibility gate names a
            # personal skill.
            blocks = {k: uuid.uuid4() for k in ("pins_personal", "pins_shared", "gated")}
            insert_block = sqlalchemy.text(
                "INSERT INTO automation_blocks (id, kind, subtype, display_name, source, "
                "source_skill_id, required_skill_id) "
                "VALUES (:id, 'action', 'ai_step', :n, :src, :sk, :req)"
            )
            conn.execute(
                insert_block,
                {
                    "id": str(blocks["pins_personal"]),
                    "n": "pins_personal",
                    "src": "library_skill",
                    "sk": str(skills["ps1"]),
                    "req": None,
                },
            )
            conn.execute(
                insert_block,
                {
                    "id": str(blocks["pins_shared"]),
                    "n": "pins_shared",
                    "src": "library_skill",
                    "sk": str(skills["shared"]),
                    "req": None,
                },
            )
            conn.execute(
                insert_block,
                {
                    "id": str(blocks["gated"]),
                    "n": "gated",
                    "src": "free_prompt",
                    "sk": None,
                    "req": str(skills["ps2"]),
                },
            )
            automation_id = _insert_role_user_and_automation(conn)
            for pos, k in enumerate(("pins_personal", "pins_shared")):
                conn.execute(
                    sqlalchemy.text(
                        "INSERT INTO automation_steps (id, automation_id, block_id, role, "
                        "position) VALUES (gen_random_uuid(), :a, :b, 'action', :p)"
                    ),
                    {"a": str(automation_id), "b": str(blocks[k]), "p": pos},
                )

        command.upgrade(db.cfg, "0139")
        with engine.begin() as conn:
            assert {
                r[0] for r in conn.execute(sqlalchemy.text("SELECT name FROM personas")).all()
            } == {"Sales"}
            assert {
                r[0] for r in conn.execute(sqlalchemy.text("SELECT name FROM skills")).all()
            } == {"shared"}
            assert (
                conn.execute(sqlalchemy.text("SELECT count(*) FROM skill_tools")).scalar_one() == 1
            )
            assert (
                conn.execute(sqlalchemy.text("SELECT count(*) FROM persona_skills")).scalar_one()
                == 1
            )
            assert {
                (r[0], r[1])
                for r in conn.execute(
                    sqlalchemy.text("SELECT user_id, persona_id FROM user_personas")
                ).all()
            } == {(u1, shared_p)}
            assert {
                r[0]
                for r in conn.execute(
                    sqlalchemy.text("SELECT display_name FROM automation_blocks")
                ).all()
            } == {"pins_shared", "gated"}
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM automation_steps WHERE block_id = :b"),
                    {"b": str(blocks["pins_shared"])},
                ).scalar_one()
                == 1
            )
            assert (
                conn.execute(sqlalchemy.text("SELECT count(*) FROM automation_steps")).scalar_one()
                == 1
            )
            assert (
                conn.execute(
                    sqlalchemy.text(
                        "SELECT required_skill_id FROM automation_blocks "
                        "WHERE display_name = 'gated'"
                    )
                ).scalar_one()
                is None
            )
            # Same name as a deleted private persona is fine; a shared
            # duplicate is not (plain unique index).
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO personas (id, name, model_id) VALUES (gen_random_uuid(), "
                    "'My skills', :m)"
                ),
                {"m": str(model_id)},
            )
            with pytest.raises(sqlalchemy.exc.IntegrityError):
                with conn.begin_nested():
                    conn.execute(
                        sqlalchemy.text(
                            "INSERT INTO personas (id, name, model_id) VALUES "
                            "(gen_random_uuid(), ' my SKILLS ', :m)"
                        ),
                        {"m": str(model_id)},
                    )
        inspector = sqlalchemy.inspect(engine)
        assert "owner_user_id" not in {c["name"] for c in inspector.get_columns("personas")}
        assert {"owner_user_id", "owner_persona_id"} <= {
            c["name"] for c in inspector.get_columns("skills")
        }

        command.downgrade(db.cfg, "0138")
        inspector = sqlalchemy.inspect(engine)
        assert "owner_user_id" in {c["name"] for c in inspector.get_columns("personas")}
        assert "owner_user_id" not in {c["name"] for c in inspector.get_columns("skills")}
        command.upgrade(db.cfg, "head")
    finally:
        engine.dispose()


def test_personal_skill_and_persona_skills_exclude_each_other_at_the_db(db_engine):
    """Migration 0139 triggers (defence in depth): a
    ``persona_skills`` row for a personal skill is refused, and a skill that
    already has ``persona_skills`` rows cannot become personal. Shared skills
    attach normally and a personal skill can be edited."""
    with db_engine.begin() as conn:
        user_id = _insert_role_and_user(conn)
        model_id = _insert_provider_and_model(conn)
        persona = _insert_persona(conn, skill_group_id=uuid.uuid4(), name="Trig", model_id=model_id)
        personal, shared, attached = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        insert = sqlalchemy.text(
            "INSERT INTO skills (id, name, display_name, owner_user_id, owner_persona_id) "
            "VALUES (:id, :n, :n, :u, :p)"
        )
        conn.execute(
            insert,
            {"id": str(personal), "n": "trg-personal", "u": str(user_id), "p": str(persona)},
        )
        conn.execute(insert, {"id": str(shared), "n": "trg-shared", "u": None, "p": None})
        conn.execute(insert, {"id": str(attached), "n": "trg-attached", "u": None, "p": None})
        attach = sqlalchemy.text(
            "INSERT INTO persona_skills (id, persona_id, skill_id) "
            "VALUES (gen_random_uuid(), :p, :s)"
        )
        # Direction 1: attaching a personal skill is refused (INSERT and UPDATE).
        with pytest.raises(sqlalchemy.exc.DBAPIError):
            with conn.begin_nested():
                conn.execute(attach, {"p": str(persona), "s": str(personal)})
        conn.execute(attach, {"p": str(persona), "s": str(shared)})
        conn.execute(attach, {"p": str(persona), "s": str(attached)})
        with pytest.raises(sqlalchemy.exc.DBAPIError):
            with conn.begin_nested():
                conn.execute(
                    sqlalchemy.text(
                        "UPDATE persona_skills SET skill_id = :s WHERE skill_id = :old"
                    ),
                    {"s": str(personal), "old": str(shared)},
                )
        # Direction 2: an attached skill cannot become personal.
        with pytest.raises(sqlalchemy.exc.DBAPIError):
            with conn.begin_nested():
                conn.execute(
                    sqlalchemy.text(
                        "UPDATE skills SET owner_user_id = :u, owner_persona_id = :p WHERE id = :id"
                    ),
                    {"u": str(user_id), "p": str(persona), "id": str(attached)},
                )
        # An existing personal skill stays editable.
        conn.execute(
            sqlalchemy.text("UPDATE skills SET display_name = 'renamed' WHERE id = :id"),
            {"id": str(personal)},
        )


# ---------------------------------------------------------------------------
# 0148 — per-model optional max output tokens
# ---------------------------------------------------------------------------


def test_llm_model_max_output_tokens_migration_up_down_up(migrated_db):
    """Migration 0148: an EXISTING model gets NULL (no cap sent);
    the CHECK accepts NULL and each bound (1, 1_000_000) and refuses one past
    either (0, 1_000_001); the downgrade drops the column and its constraint
    and the surviving row; a second upgrade restores NULL on it."""
    db = migrated_db("0147")
    engine = sqlalchemy.create_engine(db.sync_url)
    provider_id, existing = uuid.uuid4(), uuid.uuid4()

    def model_insert(conn, value) -> None:
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO llm_models (id, provider_id, model_identifier, display_name, "
                "max_output_tokens) VALUES (:id, :p, :ident, 'M', :v)"
            ),
            {
                "id": str(uuid.uuid4()),
                "p": str(provider_id),
                "ident": f"m-{uuid.uuid4().hex[:8]}",
                "v": value,
            },
        )

    select_cap = sqlalchemy.text("SELECT max_output_tokens FROM llm_models WHERE id = :id")
    try:
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_providers (id, name, kind, base_url) "
                    "VALUES (:id, 'p', 'openai_compatible', 'https://example.com')"
                ),
                {"id": str(provider_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, 'existing', 'Existing')"
                ),
                {"id": str(existing), "p": str(provider_id)},
            )

        command.upgrade(db.cfg, "0148")
        with engine.begin() as conn:
            assert conn.execute(select_cap, {"id": str(existing)}).scalar_one() is None
            for ok in (None, 1, 1_000_000):
                model_insert(conn, ok)
        for refused in (0, -1, 1_000_001):
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                model_insert(conn, refused)

        command.downgrade(db.cfg, "0147")
        inspector = sqlalchemy.inspect(engine)
        assert "max_output_tokens" not in {c["name"] for c in inspector.get_columns("llm_models")}
        assert "ck_llm_models_max_output_tokens" not in {
            c["name"] for c in inspector.get_check_constraints("llm_models")
        }
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM llm_models WHERE id = :id"),
                    {"id": str(existing)},
                ).scalar_one()
                == 1
            )

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert conn.execute(select_cap, {"id": str(existing)}).scalar_one() is None
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 0150 — per-model optional max tool result size
# ---------------------------------------------------------------------------


def test_llm_model_max_tool_result_chars_migration_up_down_up(migrated_db):
    """Migration 0150: an EXISTING model gets NULL (automatic);
    the CHECK accepts NULL and each bound (1024, 4_194_304) and refuses one
    past either (1023, 4_194_305, 0); the downgrade drops the column and its
    constraint and keeps the row; a second upgrade restores NULL on it."""
    db = migrated_db("0149")
    engine = sqlalchemy.create_engine(db.sync_url)
    provider_id, existing = uuid.uuid4(), uuid.uuid4()

    def model_insert(conn, value) -> None:
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO llm_models (id, provider_id, model_identifier, display_name, "
                "max_tool_result_chars) VALUES (:id, :p, :ident, 'M', :v)"
            ),
            {
                "id": str(uuid.uuid4()),
                "p": str(provider_id),
                "ident": f"m-{uuid.uuid4().hex[:8]}",
                "v": value,
            },
        )

    select_limit = sqlalchemy.text("SELECT max_tool_result_chars FROM llm_models WHERE id = :id")
    try:
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_providers (id, name, kind, base_url) "
                    "VALUES (:id, 'p', 'openai_compatible', 'https://example.com')"
                ),
                {"id": str(provider_id)},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO llm_models (id, provider_id, model_identifier, display_name) "
                    "VALUES (:id, :p, 'existing', 'Existing')"
                ),
                {"id": str(existing), "p": str(provider_id)},
            )

        command.upgrade(db.cfg, "0150")
        with engine.begin() as conn:
            assert conn.execute(select_limit, {"id": str(existing)}).scalar_one() is None
            for ok in (None, 1024, 4_194_304):
                model_insert(conn, ok)
        for refused in (0, -1, 1023, 4_194_305):
            with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
                model_insert(conn, refused)

        command.downgrade(db.cfg, "0149")
        inspector = sqlalchemy.inspect(engine)
        assert "max_tool_result_chars" not in {
            c["name"] for c in inspector.get_columns("llm_models")
        }
        assert "ck_llm_models_max_tool_result_chars" not in {
            c["name"] for c in inspector.get_check_constraints("llm_models")
        }
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sqlalchemy.text("SELECT count(*) FROM llm_models WHERE id = :id"),
                    {"id": str(existing)},
                ).scalar_one()
                == 1
            )

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert conn.execute(select_limit, {"id": str(existing)}).scalar_one() is None
    finally:
        engine.dispose()
