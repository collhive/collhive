"""Migration 0200 - Show usage becomes three boxes. A real up / down / up: the
old three-value column is backfilled into Model / Tokens / Cost on users and groups (Model
off everywhere), dropped with its CHECK, and restored on downgrade."""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

T = sqlalchemy.text
BOXES = {"usage_show_model", "usage_show_tokens", "usage_show_cost"}
LEVELS = ("none", "tokens", "tokens_and_cost")


def _cols(engine, table: str) -> set[str]:
    return {c["name"] for c in sqlalchemy.inspect(engine).get_columns(table)}


def test_up_down_up_backfills_the_boxes_and_restores_the_level(migrated_db):
    db = migrated_db("0199")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            for n, level in enumerate(LEVELS, start=1):
                conn.execute(
                    T(
                        "INSERT INTO users (id, email, display_name, sso_subject, role, "
                        "usage_visibility) VALUES (:i, :e, :l, :s, 'user', :l)"
                    ),
                    {"i": uuid.uuid4(), "e": f"{level}@t.local", "s": level, "l": level},
                )
                conn.execute(
                    T(
                        "INSERT INTO groups (id, name, profile_precedence, usage_visibility) "
                        "VALUES (:i, :l, :p, :l)"
                    ),
                    {"i": uuid.uuid4(), "l": level, "p": n},
                )
        assert not BOXES & _cols(engine, "users")

        command.upgrade(db.cfg, "0200")
        for table, key in (("users", "display_name"), ("groups", "name")):
            assert BOXES <= _cols(engine, table)
            assert "usage_visibility" not in _cols(engine, table)
            with engine.begin() as conn:
                got = {
                    r[0]: tuple(r[1:])
                    for r in conn.execute(
                        T(
                            f"SELECT {key}, usage_show_model, usage_show_tokens, "
                            f"usage_show_cost FROM {table} WHERE {key} IN ('none', 'tokens', "
                            "'tokens_and_cost')"
                        )
                    )
                }
            # Nobody's line changes on upgrade, and Model starts off everywhere.
            assert got == {
                "none": (False, False, False),
                "tokens": (False, True, False),
                "tokens_and_cost": (False, True, True),
            }

        # Boxes a three-value column cannot hold collapse on the way down, never hide Cost.
        with engine.begin() as conn:
            conn.execute(T("UPDATE users SET usage_show_model = true WHERE display_name = 'none'"))
            conn.execute(
                T(
                    "UPDATE users SET usage_show_tokens = false "
                    "WHERE display_name = 'tokens_and_cost'"
                )
            )
        command.downgrade(db.cfg, "0199")
        assert not BOXES & _cols(engine, "users")
        with engine.begin() as conn:
            got = dict(conn.execute(T("SELECT display_name, usage_visibility FROM users")).all())
        assert got == {"none": "none", "tokens": "tokens", "tokens_and_cost": "tokens_and_cost"}
        try:
            with engine.begin() as conn:
                conn.execute(T("UPDATE groups SET usage_visibility = 'all'"))
            raise AssertionError("the restored CHECK must refuse an unknown level")
        except sqlalchemy.exc.IntegrityError:
            pass

        command.upgrade(db.cfg, "0200")
        assert BOXES <= _cols(engine, "groups")
    finally:
        engine.dispose()
