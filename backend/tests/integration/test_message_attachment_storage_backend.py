"""Migration 0101's two `message_attachments` CHECK constraints.

  - ``ck_message_attachments_storage_backend`` — ``storage_backend`` must be
    one of the three ``StorageBackend`` values.
  - ``ck_message_attachments_backend_data_consistency`` (tightened before this migration ever
    shipped, so this is the
    ORIGINAL, not a follow-up) —
    ``(storage_backend = 'postgres' AND data IS NOT NULL AND object_key IS
    NULL) OR (storage_backend <> 'postgres' AND data IS NULL AND
    object_key IS NOT NULL AND object_key <> '')``: a ``postgres`` row
    always has bytes in ``data`` and never an ``object_key``; every other
    backend always has a non-empty ``object_key`` and never ``data``.

Every "must reject" case here is a genuine DB-level rejection (an
``IntegrityError`` from a real Postgres ``CHECK`` violation), not an
application-level guess about what the constraint says (mutation-proof: the
constraint's `op.create_check_constraint` calls were temporarily replaced with a
no-op, every "rejected" case here went red, then reverted).
"""

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Conversation, Message, MessageAttachment
from backend.db.models.identity import User
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_CONSISTENCY_CHECK = "ck_message_attachments_backend_data_consistency"
_BACKEND_CHECK = "ck_message_attachments_storage_backend"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


async def _make_message(db: AsyncSession) -> Message:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    msg = Message(conversation_id=conv.id, sequence=1, role="user", content=b"ciphertext")
    db.add(msg)
    await db.flush()
    return msg


# ===========================================================================
# Valid rows — the CHECK must not reject legitimate shapes.
# ===========================================================================


@pytest.mark.asyncio
async def test_postgres_row_with_data_is_accepted(db):
    msg = await _make_message(db)
    db.add(
        MessageAttachment(
            message_id=msg.id,
            media_type="image/png",
            data=b"some-ciphertext",
            byte_size=15,
            storage_backend="postgres",
            object_key=None,
        )
    )
    await db.flush()  # must not raise


@pytest.mark.asyncio
async def test_non_postgres_row_with_null_data_and_object_key_is_accepted(db):
    """Not reachable through the original write path (it only writes
    `postgres` rows) — but the CHECK must already allow the shape a future
    filesystem/s3 write will actually produce, since nothing in
    this migration should need touching again when those land."""
    msg = await _make_message(db)
    db.add(
        MessageAttachment(
            message_id=msg.id,
            media_type="image/png",
            data=None,
            byte_size=15,
            storage_backend="filesystem",
            object_key=f"{uuid.uuid4()}/{uuid.uuid4()}",
        )
    )
    await db.flush()  # must not raise


@pytest.mark.asyncio
async def test_default_storage_backend_is_postgres(db):
    """A row that doesn't set `storage_backend` at all gets the column
    DEFAULT — proving existing insert call sites that predate this change
    (none remain in app code, but nothing stops a future one) stay on
    `postgres` rather than silently landing on NULL/some other value."""
    msg = await _make_message(db)
    att = MessageAttachment(
        message_id=msg.id,
        media_type="image/png",
        data=b"some-ciphertext",
        byte_size=15,
    )
    db.add(att)
    await db.flush()
    await db.refresh(att)
    assert att.storage_backend == "postgres"
    assert att.object_key is None


# ===========================================================================
# Inconsistent rows — ck_message_attachments_backend_data_consistency.
#
# Full matrix (every one of these was silently
# ACCEPTED under the first version of this migration's weaker CHECK,
# which only constrained storage_backend/data and said nothing about
# object_key):
# ===========================================================================


@pytest.mark.asyncio
async def test_postgres_backend_with_null_data_is_rejected(db):
    msg = await _make_message(db)
    db.add(
        MessageAttachment(
            message_id=msg.id,
            media_type="image/png",
            data=None,
            byte_size=15,
            storage_backend="postgres",
        )
    )
    with pytest.raises(IntegrityError, match=_CONSISTENCY_CHECK):
        await db.flush()


@pytest.mark.asyncio
async def test_non_postgres_backend_with_data_is_rejected(db):
    msg = await _make_message(db)
    db.add(
        MessageAttachment(
            message_id=msg.id,
            media_type="image/png",
            data=b"should not be here",
            byte_size=15,
            storage_backend="filesystem",
            object_key="some/key",
        )
    )
    with pytest.raises(IntegrityError, match=_CONSISTENCY_CHECK):
        await db.flush()


@pytest.mark.asyncio
async def test_postgres_backend_with_an_object_key_is_rejected(db):
    """A `postgres` row with `data` correctly set but an `object_key` ALSO
    set — the shape a bug that both writes the row AND (wrongly) records
    an object_key would produce. Rejected even though `data IS NOT NULL`
    holds, because the first version of this CHECK never looked at
    `object_key` at all."""
    msg = await _make_message(db)
    db.add(
        MessageAttachment(
            message_id=msg.id,
            media_type="image/png",
            data=b"some-ciphertext",
            byte_size=15,
            storage_backend="postgres",
            object_key="should-not-be-set",
        )
    )
    with pytest.raises(IntegrityError, match=_CONSISTENCY_CHECK):
        await db.flush()


@pytest.mark.asyncio
async def test_non_postgres_backend_with_null_object_key_is_rejected(db):
    """A `filesystem`/`s3` row with `data` correctly NULL but no
    `object_key` — exactly the "a write that forgot to record the key"
    bug: read/delete's `att.object_key or ""` fallback
    would otherwise silently look the blob up under key `""`."""
    msg = await _make_message(db)
    db.add(
        MessageAttachment(
            message_id=msg.id,
            media_type="image/png",
            data=None,
            byte_size=15,
            storage_backend="filesystem",
            object_key=None,
        )
    )
    with pytest.raises(IntegrityError, match=_CONSISTENCY_CHECK):
        await db.flush()


@pytest.mark.asyncio
async def test_non_postgres_backend_with_empty_string_object_key_is_rejected(db):
    """Same bug class as the NULL case above, but via an empty string
    rather than NULL — the `or ""` fallback treats both identically, so
    the CHECK must reject both identically too."""
    msg = await _make_message(db)
    db.add(
        MessageAttachment(
            message_id=msg.id,
            media_type="image/png",
            data=None,
            byte_size=15,
            storage_backend="s3",
            object_key="",
        )
    )
    with pytest.raises(IntegrityError, match=_CONSISTENCY_CHECK):
        await db.flush()


# ===========================================================================
# Unknown storage_backend value — ck_message_attachments_storage_backend
# ===========================================================================


@pytest.mark.asyncio
async def test_unknown_storage_backend_value_is_rejected(db):
    """``data=None`` + a non-empty ``object_key`` keeps the OTHER check
    (``ck_message_attachments_backend_data_consistency``) satisfied
    regardless of the bogus value (its second disjunct only cares that
    ``storage_backend <> 'postgres'``, which any bogus string satisfies),
    isolating this failure to the enum check alone rather than tripping
    both constraints at once (Postgres reports only one, and which one is
    not something this test should depend on)."""
    msg = await _make_message(db)
    db.add(
        MessageAttachment(
            message_id=msg.id,
            media_type="image/png",
            data=None,
            byte_size=15,
            storage_backend="not-a-real-backend",
            object_key="some/key",
        )
    )
    with pytest.raises(IntegrityError, match=_BACKEND_CHECK):
        await db.flush()
