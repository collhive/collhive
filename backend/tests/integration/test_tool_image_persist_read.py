"""Integration tests — tool-image persist→read round-trip.

Covers:
  1. persist_message_attachments on an assistant message writes an encrypted row
     whose plaintext matches the original bytes.
  2. GET /api/conversations/{id} returns images on the assistant MessageOut,
     decoded correctly, with the user message returning images=[].
  3. An assistant message with no attachments returns images=[] (regression guard).
  4. Multiple images on one assistant message are all returned.

The harness reuses the session-scoped migrated-schema fixture and the
AsyncClient/ASGI transport pattern from test_image_support.py.
"""

import base64
import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    StorageBackend,
)
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.main import create_app
from backend.services._conversations_crypto import decrypt_attachment_data
from backend.services._conversations_persistence import (
    persist_assistant_message,
    persist_message_attachments,
    persist_user_message,
)
from backend.storage import get_blob_store_for_backend
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY

# ---------------------------------------------------------------------------
# Minimal PNG header: non-UTF-8-safe bytes that survive the encrypt round-trip.
# ---------------------------------------------------------------------------
_PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 10 + b"\xff\xfe"
_WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 4
_JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 12


# ---------------------------------------------------------------------------
# Per-test transactional session — rolled back after each test.
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# DB fixture helpers
# ---------------------------------------------------------------------------


async def _make_role_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_conversation(db: AsyncSession, user_id: uuid.UUID) -> Conversation:
    conv = Conversation(user_id=user_id)
    db.add(conv)
    await db.flush()
    return conv


def _make_app(user: User, db: AsyncSession):
    """Build the FastAPI app with auth + DB overridden for the given user/session."""
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return app


# ===========================================================================
# 1. persist_message_attachments on assistant message — encryption is applied
# ===========================================================================


@pytest.mark.asyncio
async def test_persist_on_assistant_message_writes_encrypted_row(db):
    """persist_message_attachments on an assistant message writes a
    MessageAttachment row whose stored data is NOT the plaintext bytes
    but correctly decrypts back to the original.
    """
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)

    # Persist user message first (required to sequence the conversation).
    await persist_user_message(db, conv, "describe the tool output")

    # Persist assistant message.
    assistant_msg = await persist_assistant_message(db, conv, "here is the rendered image")

    # Persist tool image on the assistant message.
    raw_images = [(_PNG_HEADER, "image/png")]
    attachments = await persist_message_attachments(db, assistant_msg, raw_images, user.id)

    assert len(attachments) == 1
    att = attachments[0]

    # Correct FK, metadata.
    assert att.message_id == assistant_msg.id
    assert att.media_type == "image/png"
    assert att.byte_size == len(_PNG_HEADER)

    #  A fresh write lands on the filesystem
    # backend by default — read the ciphertext back through the store
    # rather than assuming it's in `att.data` (NULL for a non-postgres row;
    # see the migration 0101 CHECK constraint).
    ciphertext = get_blob_store_for_backend(StorageBackend(att.storage_backend)).get(att.object_key)

    # Ciphertext must NOT equal the plaintext bytes.
    assert ciphertext != _PNG_HEADER

    # But decrypts back to the original.
    recovered = await decrypt_attachment_data(db, ciphertext, user.id)
    assert recovered == _PNG_HEADER


# ===========================================================================
# 2. GET /api/conversations/{id} round-trip — images returned on assistant turn
# ===========================================================================


@pytest.mark.asyncio
async def test_read_endpoint_returns_images_on_assistant_message(db):
    """GET /api/conversations/{id} returns the persisted attachment on the
    assistant MessageOut as a correctly decoded base64 image, while the
    user MessageOut carries images=[].
    """
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)

    await persist_user_message(db, conv, "show me the result")
    assistant_msg = await persist_assistant_message(db, conv, "here is what the tool produced")

    raw_images = [(_PNG_HEADER, "image/png")]
    await persist_message_attachments(db, assistant_msg, raw_images, user.id)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/conversations/{conv.id}")

    assert resp.status_code == 200
    body = resp.json()

    messages = body["messages"]
    assert len(messages) == 2

    # Identify user vs assistant by role.
    user_out = next(m for m in messages if m["role"] == "user")
    asst_out = next(m for m in messages if m["role"] == "assistant")

    # User message has no images.
    assert user_out["images"] == []

    # Assistant message has exactly one image.
    assert len(asst_out["images"]) == 1
    img = asst_out["images"][0]
    assert img["media_type"] == "image/png"
    assert base64.b64decode(img["data"]) == _PNG_HEADER


# ===========================================================================
# 3. No attachments → images=[] on read (regression guard)
# ===========================================================================


@pytest.mark.asyncio
async def test_read_endpoint_no_attachments_returns_empty_images(db):
    """An assistant message with no attachments → images=[] on the read endpoint."""
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)

    await persist_user_message(db, conv, "plain text question")
    await persist_assistant_message(db, conv, "plain text answer")

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/conversations/{conv.id}")

    assert resp.status_code == 200
    messages = resp.json()["messages"]

    for msg in messages:
        assert msg["images"] == [], f"Expected images=[] for role={msg['role']}"


# ===========================================================================
# 4. Multiple images on one assistant message — all returned in stable order
# ===========================================================================


@pytest.mark.asyncio
async def test_read_endpoint_returns_multiple_images_in_order(db):
    """Multiple attachments on one assistant message are all returned."""
    user = await _make_role_user(db)
    conv = await _make_conversation(db, user.id)

    await persist_user_message(db, conv, "render all three views")
    assistant_msg = await persist_assistant_message(db, conv, "here are all three images")

    # Three different image bytes / types.
    raw_images = [
        (_PNG_HEADER, "image/png"),
        (_WEBP_BYTES, "image/webp"),
        (_JPEG_BYTES, "image/jpeg"),
    ]
    await persist_message_attachments(db, assistant_msg, raw_images, user.id)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/conversations/{conv.id}")

    assert resp.status_code == 200
    messages = resp.json()["messages"]
    asst_out = next(m for m in messages if m["role"] == "assistant")

    assert len(asst_out["images"]) == 3

    # Each image decrypts to the matching original bytes.
    expected = [
        (_PNG_HEADER, "image/png"),
        (_WEBP_BYTES, "image/webp"),
        (_JPEG_BYTES, "image/jpeg"),
    ]
    for img_out, (expected_bytes, expected_type) in zip(asst_out["images"], expected, strict=True):
        assert img_out["media_type"] == expected_type
        assert base64.b64decode(img_out["data"]) == expected_bytes
