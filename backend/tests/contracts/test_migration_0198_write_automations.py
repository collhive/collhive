"""Migration 0198 - write automations.

A real up / down / up on a private copy: ``automation_step_tool_approvals`` moves from the
blueprint step key to the instance-step key (an existing approval lands on its owner's instance
step, the primary key and the CASCADE follow the new key), the migration REFUSES an approval it
cannot place on exactly one instance step, ``system_config.automations_allow_writes`` defaults
true on an existing row, and the downgrade restores the old key.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def _seed(conn, *, instances: int = 1):
    """A user, an own automation with one action step, ``instances`` instance rows of it (each
    with an instance-step row), a server and an approval on the blueprint step."""
    user = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO users (id, email, display_name, sso_subject, role) "
            "VALUES (:i, :e, 'U', :s, 'user')"
        ),
        {"i": user, "e": f"{user}@t.local", "s": f"sub-{user}"},
    )
    automation, step = uuid.uuid4(), uuid.uuid4()
    block = conn.execute(
        T(
            "INSERT INTO automation_blocks (id, kind, subtype, display_name, config, "
            "parameter_schema, enabled, source) VALUES (gen_random_uuid(), 'action', 'ai_step', "
            "'b', '{}', '{}', true, 'free_prompt') RETURNING id"
        )
    ).scalar_one()
    server = uuid.uuid4()
    conn.execute(
        T("INSERT INTO mcp_servers (id, display_name, kind) VALUES (:i, 's', 'builtin')"),
        {"i": server},
    )
    conn.execute(
        T("INSERT INTO automations (id, display_name) VALUES (:a, 'auto')"), {"a": automation}
    )
    conn.execute(
        T(
            "INSERT INTO automation_steps (id, automation_id, block_id, role, position, params) "
            "VALUES (:s, :a, :b, 'action', 0, '{}')"
        ),
        {"s": step, "a": automation, "b": block},
    )
    instance_steps = []
    for _ in range(instances):
        owner = uuid.uuid4() if instances > 1 else user
        if owner != user:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, :e, 'U', :s, 'user')"
                ),
                {"i": owner, "e": f"{owner}@t.local", "s": f"sub-{owner}"},
            )
        instance, instance_step = uuid.uuid4(), uuid.uuid4()
        conn.execute(
            T("INSERT INTO automation_instances (id, blueprint_id, user_id) VALUES (:i, :b, :u)"),
            {"i": instance, "b": automation, "u": owner},
        )
        conn.execute(
            T(
                "INSERT INTO automation_instance_steps (id, instance_id, step_id, params) "
                "VALUES (:i, :n, :s, '{}')"
            ),
            {"i": instance_step, "n": instance, "s": step},
        )
        instance_steps.append(instance_step)
    conn.execute(
        T(
            "INSERT INTO automation_step_tool_approvals (step_id, mcp_server_id, mcp_tool, "
            "approved_by) VALUES (:s, :m, 'send', :u)"
        ),
        {"s": step, "m": server, "u": user},
    )
    return {"step": step, "server": server, "user": user, "instance_steps": instance_steps}


def test_up_down_up(migrated_db):
    db = migrated_db("0197")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert "step_id" in _columns(engine, "automation_step_tool_approvals")
        assert "automations_allow_writes" not in _columns(engine, "system_config")
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO system_config (id, platform_version) VALUES (1, 'test') "
                    "ON CONFLICT (id) DO NOTHING"
                )
            )
            seeded = _seed(conn)

        command.upgrade(db.cfg, "0198")
        cols = _columns(engine, "automation_step_tool_approvals")
        assert "instance_step_id" in cols and "step_id" not in cols
        with engine.connect() as conn:
            rows = conn.execute(
                T(
                    "SELECT instance_step_id, mcp_server_id, mcp_tool "
                    "FROM automation_step_tool_approvals"
                )
            ).all()
            assert [(r[0], r[1], r[2]) for r in rows] == [
                (seeded["instance_steps"][0], seeded["server"], "send")
            ], "the approval moved to the owner's instance step"
            assert (
                conn.execute(T("SELECT automations_allow_writes FROM system_config")).scalar_one()
                is True
            )
            assert (
                conn.execute(
                    T("SELECT automation_approvals_backfilled_at FROM system_config")
                ).scalar_one()
                is None
            )
            pk = conn.execute(
                T(
                    "SELECT array_agg(a.attname ORDER BY a.attname) FROM pg_index i "
                    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                    "WHERE i.indrelid = 'automation_step_tool_approvals'::regclass "
                    "AND i.indisprimary"
                )
            ).scalar_one()
        assert pk == ["instance_step_id", "mcp_server_id", "mcp_tool"]
        # The row goes with its instance step.
        with engine.begin() as conn:
            conn.execute(
                T("DELETE FROM automation_instance_steps WHERE id = :i"),
                {"i": seeded["instance_steps"][0]},
            )
            assert (
                conn.execute(T("SELECT count(*) FROM automation_step_tool_approvals")).scalar_one()
                == 0
            )
            conn.execute(T("UPDATE system_config SET automations_allow_writes = false"))

        command.downgrade(db.cfg, "0197")
        assert "step_id" in _columns(engine, "automation_step_tool_approvals")
        assert "automations_allow_writes" not in _columns(engine, "system_config")
        command.upgrade(db.cfg, "head")
        with engine.connect() as conn:
            assert (
                conn.execute(T("SELECT automations_allow_writes FROM system_config")).scalar_one()
                is True
            )
    finally:
        engine.dispose()


def test_downgrade_puts_an_approval_back_on_its_blueprint_step(migrated_db):
    db = migrated_db("0197")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            seeded = _seed(conn)
        command.upgrade(db.cfg, "0198")
        command.downgrade(db.cfg, "0197")
        with engine.connect() as conn:
            assert conn.execute(
                T("SELECT step_id, mcp_tool FROM automation_step_tool_approvals")
            ).all() == [(seeded["step"], "send")]
    finally:
        engine.dispose()


def test_the_migration_refuses_an_approval_it_cannot_place(migrated_db):
    """A step with two instances (an enabled template) names no one owner: refuse, never guess."""
    db = migrated_db("0197")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            _seed(conn, instances=2)
        with pytest.raises(Exception, match="do not map to exactly one instance step"):
            command.upgrade(db.cfg, "0198")
    finally:
        engine.dispose()
