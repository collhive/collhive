"""The attachment download route and the conversation read of files.

``GET /api/conversations/{conversation_id}/attachments/{attachment_id}``
streams one attachment's decrypted bytes: owner only (anything else is a
404), a raster image whose bytes really are that image inline and everything
else — SVG and HTML included — as an attachment, with ``nosniff`` and a
sandboxing CSP on every response. ``GET /api/conversations/{id}`` lists
sandbox-only uploads and delivered files by metadata (no base64 of up to
32 MiB per file), and keeps inlining the uploads it always inlined.
"""

from __future__ import annotations

import base64
import os
import uuid
from urllib.parse import unquote

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import ATTACHMENT_DOWNLOAD_CSP
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AttachmentOrigin,
)
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.main import create_app
from backend.services._conversations_persistence import (
    persist_assistant_message,
    persist_message_attachments,
    persist_user_message,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 10 + b"\xff\xfe"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
HTML = b"<!doctype html><script>alert(1)</script>"
DXF = b"  0\nSECTION\n  2\nHEADER\n" + b"\x00" * 40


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


async def _user(db: AsyncSession) -> User:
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


async def _conversation(db: AsyncSession, user: User) -> Conversation:
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    return conv


def _client(user: User) -> AsyncClient:
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _reply_with(db, user, conv, files):
    await persist_user_message(db, conv, "make me files")
    reply = await persist_assistant_message(db, conv, "done")
    return await persist_message_attachments(
        db, reply, files, user.id, origin=AttachmentOrigin.SANDBOX_OUTPUT
    )


async def _get(user, conv, attachment):
    async with _client(user) as client:
        return await client.get(f"/api/conversations/{conv.id}/attachments/{attachment.id}")


# --- headers by type --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_raster_image_is_served_inline_with_the_hardening_headers(db):
    user = await _user(db)
    conv = await _conversation(db, user)
    [png] = await _reply_with(db, user, conv, [(PNG, "image/png", "chart.png")])

    response = await _get(user, conv, png)

    assert response.status_code == 200
    assert response.content == PNG  # the same bytes back, decrypted
    assert response.headers["content-type"] == "image/png"
    assert response.headers["content-disposition"].startswith("inline;")
    assert 'filename="chart.png"' in response.headers["content-disposition"]
    assert "filename*=UTF-8''chart.png" in response.headers["content-disposition"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert response.headers["content-security-policy"] == ATTACHMENT_DOWNLOAD_CSP
    assert response.headers["content-length"] == str(len(PNG))
    assert "no-store" in response.headers["cache-control"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "media_type", "name"),
    [
        (SVG, "image/svg+xml", "plan.svg"),
        (HTML, "text/html", "page.html"),
        (b"<root/>", "application/xml", "data.xml"),
        (b"%PDF-1.7 x", "application/pdf", "doc.pdf"),
        (DXF, "text/plain", "part.dxf"),
        (b"\x00\x01\x02", "application/octet-stream", "blob.bin"),
        (b"PK\x03\x04zip", "application/zip", "a.zip"),
    ],
)
async def test_everything_but_a_raster_image_is_an_attachment(db, data, media_type, name):
    user = await _user(db)
    conv = await _conversation(db, user)
    [att] = await _reply_with(db, user, conv, [(data, media_type, name)])

    response = await _get(user, conv, att)

    assert response.status_code == 200
    assert response.content == data
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;"), disposition
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "media_type",
    [
        "image/svg+xml",
        "image/svg+xml ",
        "IMAGE/SVG+XML",
        "text/html",
        "TEXT/HTML",
        "Text/Html",
        "text/html; charset=utf-8",
        " text/html",
        "application/xhtml+xml",
        "application/xml",
        "text/xml",
        "application/javascript",
        "application/x-unknown-thing",
        "not a media type",
    ],
)
async def test_only_allowlisted_types_are_served_under_their_own_name(db, media_type):
    user = await _user(db)
    conv = await _conversation(db, user)
    [att] = await _reply_with(db, user, conv, [(SVG, media_type, "x")])
    response = await _get(user, conv, att)
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment;")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "served"),
    [
        ("application/pdf", "application/pdf"),
        ("text/plain", "text/plain"),
        ("TEXT/PLAIN", "text/plain"),
        ("text/csv", "text/csv"),
        (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
    ],
)
async def test_allowlisted_types_keep_their_own_name_as_downloads(db, media_type, served):
    user = await _user(db)
    conv = await _conversation(db, user)
    [att] = await _reply_with(db, user, conv, [(b"%PDF-1.7 x", media_type, "f")])
    response = await _get(user, conv, att)
    assert response.headers["content-type"].split(";")[0] == served
    assert response.headers["content-disposition"].startswith("attachment;")


@pytest.mark.asyncio
async def test_a_png_label_on_html_bytes_is_not_inline(db):
    """The bytes decide: an 'image/png' that is really HTML is a download."""
    user = await _user(db)
    conv = await _conversation(db, user)
    [att] = await _reply_with(db, user, conv, [(HTML, "image/png", "evil.png")])
    response = await _get(user, conv, att)
    assert response.headers["content-disposition"].startswith("attachment;")


@pytest.mark.asyncio
async def test_a_hostile_file_name_cannot_break_the_header(db):
    user = await _user(db)
    conv = await _conversation(db, user)
    [att] = await _reply_with(
        db, user, conv, [(b"x", "text/plain", 'a"; filename=evil.exe\r\nX-Injected: 1 é.txt')]
    )
    response = await _get(user, conv, att)
    assert response.status_code == 200
    assert "x-injected" not in response.headers
    disposition = response.headers["content-disposition"]
    assert "\r" not in disposition and "\n" not in disposition
    assert disposition.count('filename="') == 1
    star = disposition.split("filename*=UTF-8''", 1)[1]
    assert unquote(star).endswith("é.txt")


@pytest.mark.asyncio
async def test_a_file_without_a_name_gets_one(db):
    user = await _user(db)
    conv = await _conversation(db, user)
    [att] = await _reply_with(db, user, conv, [(b"x", "text/plain", None)])
    response = await _get(user, conv, att)
    assert 'filename="attachment"' in response.headers["content-disposition"]


@pytest.mark.asyncio
async def test_a_users_own_upload_downloads_the_same_way(db):
    user = await _user(db)
    conv = await _conversation(db, user)
    message = await persist_user_message(db, conv, "here")
    [att] = await persist_message_attachments(
        db, message, [(DXF, "application/dxf", "p.dxf")], user.id
    )
    response = await _get(user, conv, att)
    assert response.status_code == 200 and response.content == DXF
    assert response.headers["content-disposition"].startswith("attachment;")


# --- owner only -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_another_user_gets_a_404_for_both_the_conversation_and_the_attachment(db):
    owner = await _user(db)
    stranger = await _user(db)
    conv = await _conversation(db, owner)
    [att] = await _reply_with(db, owner, conv, [(DXF, "text/plain", "p.dxf")])

    response = await _get(stranger, conv, att)

    assert response.status_code == 404
    assert DXF not in response.content
    # Their own conversation id does not unlock someone else's attachment either.
    mine = await _conversation(db, stranger)
    cross = await _get(stranger, mine, att)
    assert cross.status_code == 404
    # ... and the owner's id for the owner's attachment still works (the control).
    assert (await _get(owner, conv, att)).status_code == 200


@pytest.mark.asyncio
async def test_an_attachment_under_the_wrong_conversation_or_a_missing_one_is_404(db):
    user = await _user(db)
    conv = await _conversation(db, user)
    other = await _conversation(db, user)
    [att] = await _reply_with(db, user, conv, [(DXF, "text/plain", "p.dxf")])

    assert (await _get(user, other, att)).status_code == 404

    class Missing:
        id = uuid.uuid4()

    assert (await _get(user, conv, Missing())).status_code == 404  # type: ignore[arg-type]
    async with _client(user) as client:
        bad = await client.get(f"/api/conversations/{conv.id}/attachments/not-a-uuid")
    assert bad.status_code == 422


# --- the conversation read lists files by metadata ----------------------------------------------


@pytest.mark.asyncio
async def test_the_conversation_read_lists_delivered_and_sandbox_only_files_without_bytes(db):
    user = await _user(db)
    conv = await _conversation(db, user)
    message = await persist_user_message(db, conv, "convert these")
    uploads = await persist_message_attachments(
        db,
        message,
        [
            (DXF, "application/dxf", "part.dxf"),  # sandbox-only
            (PNG, "image/png", "photo.png"),  # readable: inlined as before
            (b"%PDF-1.4 x", "application/pdf", "spec.pdf"),  # readable: inlined as before
        ],
        user.id,
    )
    reply = await persist_assistant_message(db, conv, "done")
    delivered = await persist_message_attachments(
        db,
        reply,
        [(PNG, "image/png", "out.png"), (b"%PDF-1.4 y", "application/pdf", "out.pdf")],
        user.id,
        origin=AttachmentOrigin.SANDBOX_OUTPUT,
    )

    async with _client(user) as client:
        body = (await client.get(f"/api/conversations/{conv.id}")).json()

    user_msg = next(m for m in body["messages"] if m["role"] == "user")
    reply_msg = next(m for m in body["messages"] if m["role"] == "assistant")
    # Uploads of the model-readable kinds are inlined exactly as before (+ their id).
    assert {(i["filename"], i["media_type"]) for i in user_msg["images"]} == {
        ("photo.png", "image/png"),
        ("spec.pdf", "application/pdf"),
    }
    assert (
        base64.b64decode(
            next(i["data"] for i in user_msg["images"] if i["filename"] == "photo.png")
        )
        == PNG
    )
    assert {i["id"] for i in user_msg["images"]} == {str(uploads[1].id), str(uploads[2].id)}
    # The sandbox-only upload is metadata only.
    assert user_msg["files"] == [
        {
            "id": str(uploads[0].id),
            "filename": "part.dxf",
            "media_type": "application/dxf",
            "byte_size": len(DXF),
            "origin": "upload",
        }
    ]
    # Delivered files: metadata only, whatever their type (a PNG too).
    assert reply_msg["images"] == []
    assert {f["id"] for f in reply_msg["files"]} == {str(d.id) for d in delivered}
    assert {(f["filename"], f["origin"]) for f in reply_msg["files"]} == {
        ("out.png", "sandbox_output"),
        ("out.pdf", "sandbox_output"),
    }
    assert "data" not in str(reply_msg["files"])
    # The client's early-refusal field: no persona attaches an environment here.
    assert body["accepts_sandbox_files"] is False
    assert body["sandbox_file_max_bytes"] == 32 * 1024 * 1024
