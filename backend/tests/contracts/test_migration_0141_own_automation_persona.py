"""Migration 0141 — an employee's own automation belongs to one persona.

Its own module (the 0130 / 0134 / 0135 / 0138 tests' reasoning: the shared
migration contract tests are appended to at the end of one file by every
migration). Fresh schema, the
assigned test database, a real up/down/up: every employee-own automation is
deleted with its instance, steps, runs and webhook sidecars while admin
blueprints and employees' instances of them survive; ``persona_id`` and its
CHECK; the personal-skill step columns; the three triggers.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

from backend.db.constants import (
    PERSONAL_SKILL_BLOCK_ID,
)
from backend.tests.fixtures.migration_contracts import (
    _insert_automation_block_full,
    _insert_automation_instance_full,
    _insert_automation_run_full,
    _insert_automation_step_full,
)

T = sqlalchemy.text


def _user(conn) -> uuid.UUID:
    user_id = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO users (id, email, display_name, sso_subject, role) "
            "VALUES (:id, :e, 'U', :s, 'user')"
        ),
        {"id": user_id, "e": f"{user_id}@t.local", "s": f"sub-{user_id}"},
    )
    return user_id


def _persona(conn) -> uuid.UUID:
    persona_id = uuid.uuid4()
    conn.execute(
        T("INSERT INTO personas (id, name) VALUES (:id, :n)"),
        {"id": persona_id, "n": f"p-{persona_id}"},
    )
    return persona_id


def _count(conn, table: str, where: str, **params) -> int:
    return conn.execute(T(f"SELECT count(*) FROM {table} WHERE {where}"), params).scalar_one()


def _seed_automation(conn, *, owner: uuid.UUID | None, instance_user: uuid.UUID, block: uuid.UUID):
    """An automation (own when *owner*, else an admin blueprint) with a
    step, an instance for *instance_user* and a run."""
    automation_id = uuid.uuid4()
    conn.execute(
        T("INSERT INTO automations (id, user_id, display_name) VALUES (:id, :u, 'A')"),
        {"id": automation_id, "u": owner},
    )
    step_id = _insert_automation_step_full(conn, automation_id, block, role="trigger", position=0)
    instance_id = _insert_automation_instance_full(
        conn, blueprint_id=automation_id, user_id=instance_user
    )
    run_id = _insert_automation_run_full(conn, instance_id=instance_id)
    return automation_id, step_id, instance_id, run_id


def test_0141_deletes_own_automations_only_and_adds_the_persona_column(migrated_db):
    db = migrated_db("0140")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            employee, other = _user(conn), _user(conn)
            block = uuid.uuid4()
            _insert_automation_block_full(conn, block, kind="trigger", subtype="scheduled")
            own = _seed_automation(conn, owner=employee, instance_user=employee, block=block)
            admin = _seed_automation(conn, owner=None, instance_user=employee, block=block)
            admin_other = _seed_automation(conn, owner=None, instance_user=other, block=block)
            # monitoring conversation survives its automation's deletion
            conv = uuid.uuid4()
            conn.execute(
                T("INSERT INTO conversations (id, user_id) VALUES (:c, :u)"),
                {"c": conv, "u": employee},
            )
            conn.execute(
                T("UPDATE automation_instances SET conversation_id = :c WHERE id = :i"),
                {"c": conv, "i": own[2]},
            )

        command.upgrade(db.cfg, "0141")

        with engine.begin() as conn:
            own_auto, own_step, own_instance, own_run = own
            assert _count(conn, "automations", "id = :i", i=own_auto) == 0
            assert _count(conn, "automation_steps", "id = :i", i=own_step) == 0
            assert _count(conn, "automation_instances", "id = :i", i=own_instance) == 0
            assert _count(conn, "automation_runs", "id = :i", i=own_run) == 0
            assert _count(conn, "conversations", "id = :i", i=conv) == 1
            for kept in (admin, admin_other):
                assert _count(conn, "automations", "id = :i", i=kept[0]) == 1
                assert _count(conn, "automation_instances", "id = :i", i=kept[2]) == 1
                assert _count(conn, "automation_runs", "id = :i", i=kept[3]) == 1

            # persona_id is set iff user_id is set.
            persona = _persona(conn)
            new_id = uuid.uuid4()
            conn.execute(
                T(
                    "INSERT INTO automations (id, user_id, persona_id, display_name) "
                    "VALUES (:id, :u, :p, 'new')"
                ),
                {"id": new_id, "u": employee, "p": persona},
            )
        for u, p in ((employee, None), (None, persona)):
            with pytest.raises(sqlalchemy.exc.IntegrityError, match="ck_automations_persona_owner"):
                with engine.begin() as conn:
                    conn.execute(
                        T(
                            "INSERT INTO automations (id, user_id, persona_id, display_name) "
                            "VALUES (gen_random_uuid(), :u, :p, 'bad')"
                        ),
                        {"u": u, "p": p},
                    )

        # Deleting the persona cascades the automation and its instance.
        with engine.begin() as conn:
            instance = _insert_automation_instance_full(conn, blueprint_id=new_id, user_id=employee)
            conn.execute(T("DELETE FROM personas WHERE id = :p"), {"p": persona})
            assert _count(conn, "automations", "id = :i", i=new_id) == 0
            assert _count(conn, "automation_instances", "id = :i", i=instance) == 0

        # downgrade / upgrade round-trips the schema.
        command.downgrade(db.cfg, "0140")
        with engine.begin() as conn:
            cols = (
                conn.execute(
                    T(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'automations'"
                    )
                )
                .scalars()
                .all()
            )
            assert "persona_id" not in cols
            assert _count(conn, "automations", "id = :i", i=admin[0]) == 1
        command.upgrade(db.cfg, "0141")
    finally:
        engine.dispose()


def test_0141_marks_a_step_broken_when_its_personal_skill_is_deleted_and_guards_the_owner(
    migrated_db,
):
    db = migrated_db("0141")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            owner, stranger = _user(conn), _user(conn)
            persona = _persona(conn)
            block = PERSONAL_SKILL_BLOCK_ID  # the CHECK pins this source to one id
            conn.execute(
                T(
                    "INSERT INTO automation_blocks (id, kind, subtype, display_name, source) "
                    "VALUES (:id, 'action', 'ai_step', 'Personal skill', 'personal_skill')"
                ),
                {"id": block},
            )
            automation = uuid.uuid4()
            conn.execute(
                T(
                    "INSERT INTO automations (id, user_id, persona_id, display_name) "
                    "VALUES (:id, :u, :p, 'A')"
                ),
                {"id": automation, "u": owner, "p": persona},
            )
            mine, theirs, shared = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            for skill_id, name, skill_owner in (
                (mine, "mine", owner),
                (theirs, "theirs", stranger),
                (shared, "shared", None),
            ):
                conn.execute(
                    T(
                        "INSERT INTO skills (id, name, display_name, owner_user_id, "
                        "owner_persona_id) VALUES (:id, :n, :n, :o, :p)"
                    ),
                    {
                        "id": skill_id,
                        "n": name,
                        "o": skill_owner,
                        "p": persona if skill_owner else None,
                    },
                )

        for bad in (theirs, shared):
            with pytest.raises(sqlalchemy.exc.DBAPIError, match="personal skill step"):
                with engine.begin() as conn:
                    conn.execute(
                        T(
                            "INSERT INTO automation_steps (id, automation_id, block_id, role, "
                            "position, personal_skill_id) "
                            "VALUES (gen_random_uuid(), :a, :b, 'action', 1, :s)"
                        ),
                        {"a": automation, "b": block, "s": bad},
                    )

        step = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO automation_steps (id, automation_id, block_id, role, "
                    "position, personal_skill_id) VALUES (:id, :a, :b, 'action', 1, :s)"
                ),
                {"id": step, "a": automation, "b": block, "s": mine},
            )
        # the personal_skill source belongs to that one block id
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="personal_skill_source"):
            with engine.begin() as conn:
                conn.execute(
                    T(
                        "INSERT INTO automation_blocks (id, kind, subtype, display_name, source) "
                        "VALUES (gen_random_uuid(), 'action', 'ai_step', 'x', 'personal_skill')"
                    )
                )
        # a step cannot be both pointing at a skill and marked deleted
        with pytest.raises(sqlalchemy.exc.IntegrityError, match="personal_skill_state"):
            with engine.begin() as conn:
                conn.execute(
                    T("UPDATE automation_steps SET personal_skill_deleted = true WHERE id = :i"),
                    {"i": step},
                )

        with engine.begin() as conn:
            conn.execute(T("DELETE FROM skills WHERE id = :s"), {"s": mine})
            row = conn.execute(
                T(
                    "SELECT personal_skill_id, personal_skill_deleted "
                    "FROM automation_steps WHERE id = :i"
                ),
                {"i": step},
            ).one()
            assert row.personal_skill_id is None and row.personal_skill_deleted is True
    finally:
        engine.dispose()
