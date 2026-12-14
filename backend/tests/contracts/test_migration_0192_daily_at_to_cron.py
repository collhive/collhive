"""Migration 0192 - ``daily_at`` becomes ``cron`` + ``timezone`` (decision
2026-11-17). Real rows on a copy of the schema at 0191: a blueprint
trigger step and instance overlays; a real up/down/up."""

from __future__ import annotations

import json
import uuid

import sqlalchemy
from alembic import command

from backend.tests.fixtures.migration_contracts import (
    _insert_automation_instance,
    _insert_automation_instance_step,
    _insert_blueprint,
    _insert_role_and_user,
)

T = sqlalchemy.text


def _step(conn, automation_id, block_id, params: dict, position: int) -> uuid.UUID:
    step_id = uuid.uuid4()
    conn.execute(
        T(
            "INSERT INTO automation_steps (id, automation_id, block_id, role, position, params) "
            "VALUES (:id, :a, :b, 'trigger', :p, CAST(:params AS jsonb))"
        ),
        {
            "id": step_id,
            "a": automation_id,
            "b": block_id,
            "p": position,
            "params": json.dumps(params),
        },
    )
    return step_id


def _params(conn, table: str, row_id) -> dict:
    return conn.execute(T(f"SELECT params FROM {table} WHERE id = :i"), {"i": row_id}).scalar_one()


def test_up_down_up_rewrites_blueprint_and_instance_params(migrated_db):
    db = migrated_db("0191")
    engine = sqlalchemy.create_engine(db.sync_url)
    try:
        with engine.begin() as conn:
            user_id = _insert_role_and_user(conn)
            automation_id = _insert_blueprint(conn, user_id=None)
            block_id = uuid.uuid4()
            conn.execute(
                T(
                    "INSERT INTO automation_blocks (id, kind, subtype, display_name) "
                    "VALUES (:id, 'trigger', 'scheduled', 'Sched')"
                ),
                {"id": block_id},
            )
            blueprint_steps = {
                "padded": _step(conn, automation_id, block_id, {"daily_at": "09:05"}, 0),
                "unpadded": _step(conn, automation_id, block_id, {"daily_at": "8:00"}, 1),
                "midnight": _step(conn, automation_id, block_id, {"daily_at": "00:00"}, 2),
                "interval": _step(conn, automation_id, block_id, {"interval_seconds": 3600}, 3),
                "both": _step(
                    conn, automation_id, block_id, {"interval_seconds": 600, "daily_at": "07:30"}, 4
                ),
                "null_key": _step(
                    conn, automation_id, block_id, {"interval_seconds": 900, "daily_at": None}, 5
                ),
                "bad": _step(conn, automation_id, block_id, {"daily_at": "25:00"}, 6),
                "other": _step(conn, automation_id, block_id, {"interval_seconds": 60, "x": 1}, 7),
                # Forms the old scheduler's int() parse still ran.
                "plus": _step(conn, automation_id, block_id, {"daily_at": "+9:05"}, 8),
                "zeros": _step(conn, automation_id, block_id, {"daily_at": "009:05"}, 9),
                "spaced": _step(conn, automation_id, block_id, {"daily_at": " 7 : 30 "}, 10),
            }
            instance_id = _insert_automation_instance(
                conn, blueprint_id=automation_id, user_id=user_id
            )
            overlay_daily = _insert_automation_instance_step(
                conn,
                instance_id=instance_id,
                step_id=blueprint_steps["padded"],
                params=json.dumps({"interval_seconds": None, "daily_at": "23:59"}),
            )
            overlay_interval = _insert_automation_instance_step(
                conn,
                instance_id=instance_id,
                step_id=blueprint_steps["unpadded"],
                params=json.dumps({"interval_seconds": 120, "daily_at": None}),
            )

        command.upgrade(db.cfg, "0192")
        with engine.begin() as conn:
            up = {k: _params(conn, "automation_steps", v) for k, v in blueprint_steps.items()}
            assert up["padded"] == {"cron": "5 9 * * *", "timezone": "UTC"}
            assert up["unpadded"] == {"cron": "0 8 * * *", "timezone": "UTC"}
            assert up["midnight"] == {"cron": "0 0 * * *", "timezone": "UTC"}
            assert up["interval"] == {"interval_seconds": 3600}
            assert up["both"] == {
                "interval_seconds": 600,
                "cron": "30 7 * * *",
                "timezone": "UTC",
            }
            assert up["null_key"] == {"interval_seconds": 900, "cron": None}
            assert up["bad"] == {}
            for key in ("plus", "zeros"):
                assert up[key] == {"cron": "5 9 * * *", "timezone": "UTC"}
            assert up["spaced"] == {"cron": "30 7 * * *", "timezone": "UTC"}
            assert up["other"] == {"interval_seconds": 60, "x": 1}
            assert _params(conn, "automation_instance_steps", overlay_daily) == {
                "interval_seconds": None,
                "cron": "59 23 * * *",
                "timezone": "UTC",
            }
            assert _params(conn, "automation_instance_steps", overlay_interval) == {
                "interval_seconds": 120,
                "cron": None,
            }
            # A cron the editor wrote after the upgrade: not a daily one.
            conn.execute(
                T("UPDATE automation_steps SET params = CAST(:p AS jsonb) WHERE id = :i"),
                {
                    "p": json.dumps({"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}),
                    "i": blueprint_steps["interval"],
                },
            )
            conn.execute(
                T("UPDATE automation_steps SET params = CAST(:p AS jsonb) WHERE id = :i"),
                {
                    "p": json.dumps({"cron": "0 9 * * *", "timezone": "Europe/Berlin"}),
                    "i": blueprint_steps["other"],
                },
            )

        command.downgrade(db.cfg, "0191")
        with engine.begin() as conn:
            down = {k: _params(conn, "automation_steps", v) for k, v in blueprint_steps.items()}
            assert down["padded"] == {"daily_at": "09:05"}
            assert down["unpadded"] == {"daily_at": "08:00"}
            assert down["midnight"] == {"daily_at": "00:00"}
            assert down["both"] == {"interval_seconds": 600, "daily_at": "07:30"}
            assert down["null_key"] == {"interval_seconds": 900, "daily_at": None}
            # Not the exact daily-UTC shape: left in place.
            assert down["interval"] == {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}
            assert down["other"] == {"cron": "0 9 * * *", "timezone": "Europe/Berlin"}
            assert _params(conn, "automation_instance_steps", overlay_daily) == {
                "interval_seconds": None,
                "daily_at": "23:59",
            }
            assert _params(conn, "automation_instance_steps", overlay_interval) == {
                "interval_seconds": 120,
                "daily_at": None,
            }

        command.upgrade(db.cfg, "head")
        with engine.begin() as conn:
            assert _params(conn, "automation_steps", blueprint_steps["padded"]) == {
                "cron": "5 9 * * *",
                "timezone": "UTC",
            }
    finally:
        engine.dispose()
