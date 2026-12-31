"""Migration 0224 - phone and desktop notifications.

A real up / down / up on a private database: ``push_subscriptions`` (``endpoint_hash`` unique, the
three flags true by default, ``user_id`` cascading), ``push_vapid_keys`` (a singleton),
``chat_presence`` (one row per open chat window, ``user_id`` cascading) and
``system_config.push_notifications_enabled`` (NOT NULL, true for the existing row); the downgrade
drops all four and leaves the users and the config row.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy
from alembic import command

T = sqlalchemy.text


def test_up_down_up(migrated_db):
    db = migrated_db("0223")
    engine = sqlalchemy.create_engine(db.sync_url)

    def tables() -> set[str]:
        return set(sqlalchemy.inspect(engine).get_table_names())

    def config_columns() -> dict[str, dict]:
        return {c["name"]: c for c in sqlalchemy.inspect(engine).get_columns("system_config")}

    user_id = uuid.uuid4()
    try:
        assert "push_subscriptions" not in tables() and "push_vapid_keys" not in tables()
        assert "chat_presence" not in tables()
        assert "push_notifications_enabled" not in config_columns()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO system_config (id, platform_version) "
                    "SELECT 1, '0.0.0' WHERE NOT EXISTS (SELECT 1 FROM system_config)"
                )
            )
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:u, :e, 'T', :s, 'user')"
                ),
                {"u": user_id, "e": f"{user_id}@t.test", "s": f"sub-{user_id}"},
            )

        command.upgrade(db.cfg, "0224")
        col = config_columns()["push_notifications_enabled"]
        assert col["nullable"] is False and "true" in str(col["default"])
        with engine.begin() as conn:
            # The existing row is on: nobody had to opt in to the switch.
            assert (
                conn.execute(T("SELECT push_notifications_enabled FROM system_config")).scalar_one()
                is True
            )
            conn.execute(
                T(
                    "INSERT INTO push_subscriptions (id, user_id, endpoint_hash, endpoint, p256dh, "
                    "auth) VALUES (:i, :u, 'h1', '\\x01', '\\x02', '\\x03')"
                ),
                {"i": uuid.uuid4(), "u": user_id},
            )
            row = conn.execute(
                T(
                    "SELECT notify_answers, notify_waiting, notify_automations, created_at, "
                    "last_used_at FROM push_subscriptions"
                )
            ).one()
            assert row[:3] == (True, True, True)
            assert row[3] is not None and row[4] is None
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO push_subscriptions (id, user_id, endpoint_hash, endpoint, "
                    "p256dh, auth) VALUES (:i, :u, 'h1', '\\x01', '\\x02', '\\x03')"
                ),
                {"i": uuid.uuid4(), "u": user_id},
            )
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO push_vapid_keys (id, public_key, private_key) "
                    "VALUES (1, 'p', '\\x01')"
                )
            )
        with pytest.raises(sqlalchemy.exc.IntegrityError), engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO push_vapid_keys (id, public_key, private_key) "
                    "VALUES (2, 'p', '\\x01')"
                )
            )
        with engine.begin() as conn:
            conn.execute(
                T("INSERT INTO chat_presence (id, user_id) VALUES (:i, :u)"),
                {"i": uuid.uuid4(), "u": user_id},
            )
            conn.execute(T("DELETE FROM users WHERE id = :u"), {"u": user_id})
            # The device goes with its owner.
            assert conn.execute(T("SELECT count(*) FROM push_subscriptions")).scalar_one() == 0
            # ... and so do its open windows.
            assert conn.execute(T("SELECT count(*) FROM chat_presence")).scalar_one() == 0
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:u, :e, 'T', :s, 'user')"
                ),
                {"u": user_id, "e": f"{user_id}@t.test", "s": f"sub-{user_id}"},
            )

        command.downgrade(db.cfg, "0223")
        assert "push_subscriptions" not in tables() and "push_vapid_keys" not in tables()
        assert "chat_presence" not in tables()
        assert "push_notifications_enabled" not in config_columns()
        with engine.begin() as conn:
            assert (
                conn.execute(
                    T("SELECT count(*) FROM users WHERE id = :u"), {"u": user_id}
                ).scalar_one()
                == 1
            )
            assert conn.execute(T("SELECT count(*) FROM system_config")).scalar_one() == 1

        command.upgrade(db.cfg, "0224")
        assert "push_subscriptions" in tables() and "push_vapid_keys" in tables()
        assert "chat_presence" in tables()
        assert "push_notifications_enabled" in config_columns()
    finally:
        engine.dispose()
