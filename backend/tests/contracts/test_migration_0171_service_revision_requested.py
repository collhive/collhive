"""Migration 0171 - the ``service_revision_requested`` audit type. Its own module (the 0170 test's
reasoning): a real up / down /
up on a fresh schema. The type is refused before, accepted after, and a row of
the type survives the downgrade (the narrowed CHECK is ``NOT VALID``:
``audit_admin_actions`` is append-only) while new ones are refused.
"""

from __future__ import annotations

import uuid

import sqlalchemy
from alembic import command

from backend.db.constants import (
    AdminActionType,
)

T = sqlalchemy.text
_INSERT = (
    "INSERT INTO audit_admin_actions (id, admin_user_id, action_type, status) "
    "VALUES (gen_random_uuid(), :u, :t, 'confirmed')"
)


def _refused(engine, action_type: str, user) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(T(_INSERT), {"u": user, "t": action_type})
    except sqlalchemy.exc.IntegrityError:
        return True
    return False


def test_the_revision_requested_type_up_down_up(migrated_db):
    assert AdminActionType.SERVICE_REVISION_REQUESTED == "service_revision_requested"
    db = migrated_db("0170")
    engine = sqlalchemy.create_engine(db.sync_url)
    new = "service_revision_requested"
    try:
        user = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                T(
                    "INSERT INTO users (id, email, display_name, sso_subject, role) "
                    "VALUES (:i, 'u@x', 'U', 's', 'admin')"
                ),
                {"i": user},
            )
        assert _refused(engine, new, user)
        assert not _refused(engine, "service_build_requested", user)

        command.upgrade(db.cfg, "0171")
        assert not _refused(engine, new, user)
        assert _refused(engine, "service_nonsense", user)

        command.downgrade(db.cfg, "0170")
        with engine.begin() as conn:
            kept = conn.execute(
                T("SELECT count(*) FROM audit_admin_actions WHERE action_type = :t"), {"t": new}
            ).scalar_one()
        assert kept == 1  # append-only: the row stays
        assert _refused(engine, new, user)
        assert not _refused(engine, "service_deleted", user)

        command.upgrade(db.cfg, "0171")
        assert not _refused(engine, new, user)
    finally:
        engine.dispose()
