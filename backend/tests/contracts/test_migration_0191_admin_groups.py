"""Migration 0191 - admin groups. A real up / down / up on a fresh schema: the
three tables, the value check, the case-insensitive unique name, the deferrable unique
precedence, the cascades, SET NULL on a deleted profile, and the audit action-type check."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text
_TABLES = {"groups", "group_members", "group_personas"}


def _refused(engine, sql: str, params: dict | None = None) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(sql), params or {})
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def _tables(engine) -> set[str]:
    return set(sqlalchemy.inspect(engine).get_table_names())


def _group(engine, name: str, precedence: int, **cols) -> uuid.UUID:
    gid = uuid.uuid4()
    extra = "".join(f", {k}" for k in cols)
    vals = "".join(f", :{k}" for k in cols)
    with engine.begin() as conn:
        conn.execute(
            T(
                f"INSERT INTO groups (id, name, profile_precedence{extra}) "
                f"VALUES (:i, :n, :p{vals})"
            ),
            {"i": gid, "n": name, "p": precedence, **cols},
        )
    return gid


def _user(engine) -> uuid.UUID:
    uid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO users (id, email, display_name, role) VALUES (:i, :e, 'U', 'user')"),
            {"i": uid, "e": f"{uid}@t.local"},
        )
    return uid


def _persona(engine) -> uuid.UUID:
    pid = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            T("INSERT INTO personas (id, name) VALUES (:i, :n)"), {"i": pid, "n": str(pid)}
        )
    return pid


def _count(engine, table: str) -> int:
    with engine.begin() as conn:
        return conn.execute(T(f"SELECT count(*) FROM {table}")).scalar_one()


def test_up_down_up_creates_and_drops_the_tables(migrated_db):
    db = migrated_db("0190")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        assert not _TABLES & _tables(engine)
        command.upgrade(db.cfg, "0191")
        assert _TABLES <= _tables(engine)
        defaults = {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns("groups")}
        gid = _group(engine, "Finance", 1)
        with engine.begin() as conn:
            row = conn.execute(
                T(
                    "SELECT debug_enabled, usage_visibility, members_are_admins, "
                    "security_profile_id FROM groups WHERE id = :i"
                ),
                {"i": gid},
            ).one()
        assert tuple(row) == (False, "none", False, None)
        assert {"created_at", "updated_at"} <= set(defaults)
        command.downgrade(db.cfg, "0190")
        assert not _TABLES & _tables(engine)
        command.upgrade(db.cfg, "0191")
        assert _TABLES <= _tables(engine)
    finally:
        engine.dispose()


def test_usage_visibility_check(migrated_db):
    db = migrated_db("0191")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        for n, value in enumerate(("none", "tokens", "tokens_and_cost")):
            _group(engine, f"ok-{value}", n, usage_visibility=value)
        assert _refused(
            engine,
            "INSERT INTO groups (id, name, profile_precedence, usage_visibility) "
            "VALUES (gen_random_uuid(), 'bad', 99, 'everything')",
        )
    finally:
        engine.dispose()


def test_name_is_unique_case_insensitively(migrated_db):
    db = migrated_db("0191")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        _group(engine, "Finance", 1)
        assert _refused(
            engine,
            "INSERT INTO groups (id, name, profile_precedence) "
            "VALUES (gen_random_uuid(), 'FINANCE', 2)",
        )
        _group(engine, "Finance Two", 2)
    finally:
        engine.dispose()


def test_precedence_is_unique_but_deferred_so_a_swap_works_in_one_transaction(migrated_db):
    db = migrated_db("0191")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        a, b = _group(engine, "A", 1), _group(engine, "B", 2)
        assert _refused(
            engine,
            "INSERT INTO groups (id, name, profile_precedence) VALUES (gen_random_uuid(), 'C', 1)",
        )
        with engine.begin() as conn:
            conn.execute(T("UPDATE groups SET profile_precedence = 2 WHERE id = :i"), {"i": a})
            conn.execute(T("UPDATE groups SET profile_precedence = 1 WHERE id = :i"), {"i": b})
        with engine.begin() as conn:
            got = dict(conn.execute(T("SELECT id, profile_precedence FROM groups")).all())
        assert got == {a: 2, b: 1}
    finally:
        engine.dispose()


def test_members_and_personas_are_unique_and_cascade_from_both_parents(migrated_db):
    db = migrated_db("0191")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        g1, g2 = _group(engine, "G1", 1), _group(engine, "G2", 2)
        u1, u2 = _user(engine), _user(engine)
        p1, p2 = _persona(engine), _persona(engine)
        member = (
            "INSERT INTO group_members (id, group_id, user_id) VALUES (gen_random_uuid(), :g, :u)"
        )
        persona = (
            "INSERT INTO group_personas (id, group_id, persona_id) "
            "VALUES (gen_random_uuid(), :g, :p)"
        )
        for g, u in ((g1, u1), (g1, u2), (g2, u1)):
            assert not _refused(engine, member, {"g": g, "u": u})
        for g, p in ((g1, p1), (g1, p2), (g2, p1)):
            assert not _refused(engine, persona, {"g": g, "p": p})
        assert _refused(engine, member, {"g": g1, "u": u1})
        assert _refused(engine, persona, {"g": g1, "p": p1})

        with engine.begin() as conn:  # deleting a user / persona drops their rows
            conn.execute(T("DELETE FROM users WHERE id = :i"), {"i": u1})
            conn.execute(T("DELETE FROM personas WHERE id = :i"), {"i": p1})
        assert (_count(engine, "group_members"), _count(engine, "group_personas")) == (1, 1)
        with engine.begin() as conn:  # deleting a group drops its rows
            conn.execute(T("DELETE FROM groups WHERE id = :i"), {"i": g1})
        assert (_count(engine, "group_members"), _count(engine, "group_personas")) == (0, 0)
    finally:
        engine.dispose()


def test_deleting_a_profile_clears_the_groups_reference(migrated_db):
    db = migrated_db("0191")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        pid = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(T("INSERT INTO security_profiles (id, name) VALUES (:i, 'P')"), {"i": pid})
        gid = _group(engine, "G", 1, security_profile_id=pid)
        with engine.begin() as conn:
            conn.execute(T("DELETE FROM security_profiles WHERE id = :i"), {"i": pid})
            assert (
                conn.execute(
                    T("SELECT security_profile_id FROM groups WHERE id = :i"), {"i": gid}
                ).scalar_one()
                is None
            )
    finally:
        engine.dispose()


_GROUP_ACTIONS = (
    "group_created",
    "group_renamed",
    "group_deleted",
    "group_member_added",
    "group_member_removed",
    "group_persona_connected",
    "group_persona_disconnected",
    "group_security_profile_changed",
    "group_precedence_changed",
    "group_debug_enabled_changed",
    "group_usage_visibility_changed",
    "group_admin_flag_changed",
)


def _audit(engine, admin: uuid.UUID, action: str) -> bool:
    """True when the database REFUSED the row."""
    return _refused(
        engine,
        "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
        "VALUES (gen_random_uuid(), :u, :a, 'confirmed')",
        {"u": admin, "a": action},
    )


def test_audit_action_check_gains_the_group_actions_and_downgrade_keeps_the_rows(migrated_db):
    db = migrated_db("0190")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        admin = _user(engine)
        assert _audit(engine, admin, "group_created")  # 0190 does not know it
        command.upgrade(db.cfg, "0191")
        for action in _GROUP_ACTIONS:
            assert not _audit(engine, admin, action), action
        assert _audit(engine, admin, "group_exploded")
        assert not _audit(engine, admin, "user_created")  # an old value still passes

        command.downgrade(db.cfg, "0190")  # append-only rows survive (NOT VALID check)
        assert _count(engine, "audit_admin_actions") >= len(_GROUP_ACTIONS)
        assert _audit(engine, admin, "group_created")
        assert not _audit(engine, admin, "user_created")
        command.upgrade(db.cfg, "0191")
        assert not _audit(engine, admin, "group_created")
    finally:
        engine.dispose()
