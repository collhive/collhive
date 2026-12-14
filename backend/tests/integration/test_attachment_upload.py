"""The attachment upload route and pending uploads.

``POST /api/conversations/{id}/attachments`` (and the variant before the
conversation exists) takes ONE file as the raw request body, reads it under a
byte counter, and stores it as a pending upload that a chat frame's
``attachment_ids`` later binds. Committed worlds on real connections (the
persona-run world of ``test_environment_sessions_persona.py``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy import text as sql_text

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import (
    ENVIRONMENT_ATTACHMENT_MAX_BYTES,
    MAX_DOCUMENT_BYTES,
    MAX_IMAGE_BYTES,
    UPLOAD_FILENAME_HEADER,
)
from backend.db.models.conversations import MessageAttachment
from backend.main import create_app
from backend.services import attachment_uploads as uploads
from backend.services.errors import ConflictError, ValidationError
from backend.storage import get_blob_store_for_backend
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_environment_sessions_persona import (  # noqa: F401
    _truncate_after,
    _world,
)
from backend.tests.integration.test_user_personas_service import make_user

DXF = b"  0\nSECTION\n  2\nHEADER\n" + b"\x00\x01" * 20
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _client(user) -> AsyncClient:
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _select(w) -> None:
    async with w.maker() as s:
        await s.execute(
            sql_text(
                "INSERT INTO conversation_personas (id, conversation_id, persona_id, position) "
                "VALUES (gen_random_uuid(), :c, :p, 0)"
            ),
            {"c": w.conversation_id, "p": w.persona.id},
        )
        await s.commit()


def _url(w) -> str:
    return f"/api/conversations/{w.conversation_id}/attachments"


async def _post(w, body, *, media_type="application/dxf", name="part.dxf", url=None, headers=None):
    h = {"Content-Type": media_type, **(headers or {})}
    if name is not None:
        h[UPLOAD_FILENAME_HEADER] = quote(name, safe="")
    async with _client(w.user) as client:
        return await client.post(url or _url(w), content=body, headers=h)


async def _row(w, attachment_id) -> MessageAttachment | None:
    async with w.maker() as s:
        return await s.get(MessageAttachment, uuid.UUID(str(attachment_id)))


@pytest.mark.asyncio
async def test_a_sandbox_only_file_is_stored_pending_with_an_environment_persona():
    w = await _world()
    try:
        await _select(w)
        response = await _post(w, DXF)
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["filename"] == "part.dxf"
        assert body["media_type"] == "application/dxf"
        assert body["byte_size"] == len(DXF)
        row = await _row(w, body["attachment_id"])
        # Pending: owned by the sender, for this conversation, bound to no message.
        assert row.message_id is None
        assert (row.user_id, row.conversation_id) == (w.user.id, w.conversation_id)
        assert row.origin == "upload"
        # The bytes are in the blob store, encrypted.
        stored = get_blob_store_for_backend(row.storage_backend).get(row.object_key)
        assert stored != DXF and len(stored) > 0
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_sandbox_only_file_is_refused_without_an_environment_persona():
    w = await _world()
    try:
        # No persona selected for the conversation: nothing attaches an environment.
        response = await _post(w, DXF)
        assert response.status_code == 400
        assert "execution environment" in response.json()["detail"]
        async with w.maker() as s:
            assert (await s.execute(select(MessageAttachment))).scalars().all() == []
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_readable_file_needs_no_environment():
    w = await _world()
    try:
        response = await _post(w, PNG, media_type="image/png", name="p.png")
        assert response.status_code == 201, response.text
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_before_the_conversation_exists_the_gate_reads_the_personas_in_the_query():
    w = await _world()
    try:
        url = "/api/conversations/attachments"
        refused = await _post(w, DXF, url=url)
        assert refused.status_code == 400
        allowed = await _post(w, DXF, url=f"{url}?persona_ids={w.persona.id}")
        assert allowed.status_code == 201, allowed.text
        row = await _row(w, allowed.json()["attachment_id"])
        assert row.conversation_id is None and row.user_id == w.user.id
        bad = await _post(w, DXF, url=f"{url}?persona_ids=nope")
        assert bad.status_code == 400
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_another_users_conversation_is_a_404():
    w = await _world()
    try:
        await _select(w)
        async with w.maker() as s:
            stranger = await make_user(s)
            await s.commit()
        async with _client(w.user) as client:  # the owner: works
            ok = await client.post(_url(w), content=PNG, headers={"Content-Type": "image/png"})
        assert ok.status_code == 201
        async with _client(stranger) as client:
            denied = await client.post(_url(w), content=PNG, headers={"Content-Type": "image/png"})
        assert denied.status_code == 404
    finally:
        await w.engine.dispose()


# --- size is enforced while reading ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "limit"),
    [
        ("image/png", MAX_IMAGE_BYTES),
        ("text/plain", MAX_DOCUMENT_BYTES),
        ("application/dxf", ENVIRONMENT_ATTACHMENT_MAX_BYTES),
    ],
)
async def test_an_oversized_body_is_refused_without_reading_it_to_the_end(media_type, limit):
    w = await _world()
    try:
        await _select(w)
        pulled = 0
        chunk = b"\x00" * (1024 * 1024)
        total_chunks = limit // len(chunk) + 200  # a body far bigger than the cap

        async def body():
            nonlocal pulled
            for _ in range(total_chunks):
                pulled += 1
                yield chunk

        response = await _post(w, body(), media_type=media_type, name="big.bin")
        assert response.status_code == 413
        # Stopped one chunk past the cap: nowhere near the whole body was pulled.
        assert pulled <= limit // len(chunk) + 3
        async with w.maker() as s:
            assert (await s.execute(select(MessageAttachment))).scalars().all() == []
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_file_exactly_at_the_cap_is_accepted_and_one_byte_over_is_not():
    w = await _world()
    try:
        await _select(w)
        at_cap = await _post(w, b"\x00" * MAX_IMAGE_BYTES, media_type="image/png", name="a.png")
        assert at_cap.status_code == 201, at_cap.text
        over = await _post(w, b"\x00" * (MAX_IMAGE_BYTES + 1), media_type="image/png", name="b.png")
        assert over.status_code == 413
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_declared_length_over_the_cap_is_refused_before_reading():
    w = await _world()
    try:
        await _select(w)
        pulled = 0

        async def body():
            nonlocal pulled
            pulled += 1
            yield b"x"

        response = await _post(
            w,
            body(),
            media_type="image/png",
            headers={"Content-Length": str(MAX_IMAGE_BYTES + 1)},
        )
        assert response.status_code == 413
        assert pulled == 0
    finally:
        await w.engine.dispose()


# --- the media type and the name ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("IMAGE/PNG", "image/png"),
        ("image/png; charset=binary", "image/png"),
        ("  Text/Plain ;x=y", "text/plain"),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", None),
        (None, "application/octet-stream"),
        ("", "application/octet-stream"),
    ],
)
def test_media_types_are_normalised(raw, expected):
    assert uploads.normalise_media_type(raw) == (expected or raw)


@pytest.mark.parametrize(
    "raw",
    [
        "garbage",
        "a/b/c",
        "/png",
        "image/",
        "image/png\r\nX-Evil: 1",
        "image/p\nng",
        "ima ge/png",
        "a/b\x00",
    ],
)
def test_a_malformed_media_type_is_refused(raw):
    with pytest.raises(ValidationError):
        uploads.normalise_media_type(raw)


@pytest.mark.asyncio
async def test_the_route_normalises_the_type_and_refuses_a_bad_one():
    w = await _world()
    try:
        ok = await _post(w, PNG, media_type="IMAGE/PNG; charset=x", name="p.png")
        assert ok.status_code == 201 and ok.json()["media_type"] == "image/png"
        bad = await _post(w, PNG, media_type="not a type", name="p.png")
        assert bad.status_code == 400
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_the_file_name_goes_through_the_hardened_sanitiser():
    w = await _world()
    try:
        response = await _post(w, PNG, media_type="image/png", name="../../x/‮gnp.exe")
        assert response.status_code == 201
        assert response.json()["filename"] == "gnp.exe"
        none = await _post(w, PNG, media_type="image/png", name=None)
        assert none.json()["filename"] is None
        long = await _post(w, PNG, media_type="image/png", name="图" * 200 + ".png")
        assert len(long.json()["filename"].encode()) <= 200
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_an_empty_body_is_refused():
    w = await _world()
    try:
        response = await _post(w, b"", media_type="image/png")
        assert response.status_code == 400
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_user_holds_a_limited_number_of_pending_uploads(monkeypatch):
    monkeypatch.setattr(uploads, "MAX_PENDING_UPLOADS_PER_USER", 2)
    w = await _world()
    try:
        for _ in range(2):
            assert (await _post(w, PNG, media_type="image/png")).status_code == 201
        assert (await _post(w, PNG, media_type="image/png")).status_code == 409
    finally:
        await w.engine.dispose()


# --- binding and orphans -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_binding_claims_a_pending_upload_once_and_keeps_the_listed_order():
    w = await _world()
    try:
        first = await _post(w, PNG, media_type="image/png", name="1.png")
        second = await _post(w, PNG, media_type="image/png", name="2.png")
        ids = [uuid.UUID(second.json()["attachment_id"]), uuid.UUID(first.json()["attachment_id"])]
        async with w.maker() as s:
            message_id = (
                await s.execute(
                    sql_text(
                        "INSERT INTO messages (id, conversation_id, sequence, role, content) "
                        "VALUES (gen_random_uuid(), :c, 1, 'user', '\\x00') RETURNING id"
                    ),
                    {"c": w.conversation_id},
                )
            ).scalar_one()
            await s.commit()
        pending = await uploads.validate_pending_uploads(w.user.id, w.conversation_id, ids)
        assert [p.filename for p in pending] == ["2.png", "1.png"]
        await uploads.bind_pending_uploads(
            user_id=w.user.id,
            conversation_id=w.conversation_id,
            message_id=message_id,
            attachment_ids=ids,
        )
        async with w.maker() as s:
            rows = (
                (
                    await s.execute(
                        select(MessageAttachment)
                        .where(MessageAttachment.message_id == message_id)
                        .order_by(MessageAttachment.created_at)
                    )
                )
                .scalars()
                .all()
            )
        assert [r.filename for r in rows] == ["2.png", "1.png"]
        # A second bind (another message, or the same) claims nothing and fails.
        with pytest.raises(ValidationError):
            await uploads.bind_pending_uploads(
                user_id=w.user.id,
                conversation_id=w.conversation_id,
                message_id=message_id,
                attachment_ids=ids[:1],
            )
        with pytest.raises(ValidationError):
            await uploads.validate_pending_uploads(w.user.id, w.conversation_id, ids[:1])
        # A bind by someone else claims nothing, whatever the ids.
        second_id = ids[0]
        async with w.maker() as s:
            stranger = await make_user(s)
            await s.commit()
        fresh = (await _post(w, PNG, media_type="image/png", name="3.png")).json()
        with pytest.raises(ValidationError):
            await uploads.bind_pending_uploads(
                user_id=stranger.id,
                conversation_id=w.conversation_id,
                message_id=message_id,
                attachment_ids=[uuid.UUID(fresh["attachment_id"])],
            )
        assert second_id is not None
        # Someone else's id reads the same as an unknown one.
        with pytest.raises(ValidationError):
            await uploads.validate_pending_uploads(uuid.uuid4(), w.conversation_id, ids[:1])
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_validation_caps_the_count_and_refuses_duplicates():
    w = await _world()
    try:
        one = (await _post(w, PNG, media_type="image/png")).json()["attachment_id"]
        uid = uuid.UUID(one)
        with pytest.raises(ValidationError, match="Too many"):
            await uploads.validate_pending_uploads(
                w.user.id, w.conversation_id, [uuid.uuid4() for _ in range(6)]
            )
        with pytest.raises(ValidationError, match="twice"):
            await uploads.validate_pending_uploads(w.user.id, w.conversation_id, [uid, uid])
        with pytest.raises(ValidationError):
            await uploads.validate_pending_uploads(
                w.user.id, uuid.uuid4(), [uid]
            )  # made for a different conversation
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_the_reaper_deletes_old_pending_uploads_and_their_blobs_only():
    w = await _world()
    try:
        old = (await _post(w, PNG, media_type="image/png", name="old.png")).json()
        fresh = (await _post(w, PNG, media_type="image/png", name="fresh.png")).json()
        old_row = await _row(w, old["attachment_id"])
        store = get_blob_store_for_backend(old_row.storage_backend)
        assert store.get(old_row.object_key)
        async with w.maker() as s:
            await s.execute(
                sql_text("UPDATE message_attachments SET created_at = :t WHERE id = :i"),
                {"t": datetime.now(UTC) - timedelta(hours=25), "i": old_row.id},
            )
            await s.commit()
        removed = await uploads.reap_expired_pending_uploads()
        assert removed == 1
        assert await _row(w, old["attachment_id"]) is None
        assert await _row(w, fresh["attachment_id"]) is not None
        with pytest.raises(FileNotFoundError):
            store.get(old_row.object_key)
        assert await uploads.reap_expired_pending_uploads() == 0
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_the_conversation_retention_loop_runs_the_pending_reaper():
    import inspect

    from backend.conversations import reaper

    assert "reap_expired_pending_uploads" in inspect.getsource(reaper.run_conversation_reaper_loop)


@pytest.mark.asyncio
async def test_a_conversation_delete_removes_its_pending_uploads_blobs():
    from backend.services import conversations as conversations_svc

    w = await _world()
    try:
        info = (await _post(w, PNG, media_type="image/png")).json()
        row = await _row(w, info["attachment_id"])
        store = get_blob_store_for_backend(row.storage_backend)
        await conversations_svc.delete_conversation(w.user.id, w.conversation_id)
        assert await _row(w, info["attachment_id"]) is None  # the row cascades
        with pytest.raises(FileNotFoundError):
            store.get(row.object_key)
    finally:
        await w.engine.dispose()


# --- the WebSocket is back to its default frame size ---------------------------------------------


def test_nothing_widens_the_websocket_frame_any_more():
    root = Path(__file__).resolve().parents[3]
    for name in ("backend/docker-entrypoint.sh", "Makefile"):
        text = (root / name).read_text()
        assert "ws-max-size" not in text, name


# --- the per-user cap holds in parallel; slots; the reaper race; the owner check ---------------


@pytest.mark.asyncio
async def test_the_pending_cap_holds_against_parallel_uploads(monkeypatch):
    import asyncio

    monkeypatch.setattr(uploads, "MAX_PENDING_UPLOADS_PER_USER", 5)
    w = await _world()
    try:
        results = await asyncio.gather(
            *[
                uploads.store_pending_upload(
                    user_id=w.user.id,
                    conversation_id=w.conversation_id,
                    media_type="image/png",
                    filename=f"{i}.png",
                    data=PNG,
                )
                for i in range(40)
            ],
            return_exceptions=True,
        )
        stored = [r for r in results if not isinstance(r, BaseException)]
        refused = [r for r in results if isinstance(r, ConflictError)]
        assert len(stored) == 5
        assert len(refused) == 35
        async with w.maker() as s:
            held = (
                await s.execute(
                    select(func.count())
                    .select_from(MessageAttachment)
                    .where(MessageAttachment.message_id.is_(None))
                )
            ).scalar_one()
        assert held == 5
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_user_at_the_cap_is_refused_before_the_body_is_read(monkeypatch):
    monkeypatch.setattr(uploads, "MAX_PENDING_UPLOADS_PER_USER", 1)
    w = await _world()
    try:
        assert (await _post(w, PNG, media_type="image/png")).status_code == 201
        pulled = 0

        async def body():
            nonlocal pulled
            for _ in range(5):
                pulled += 1
                yield b"x" * 1024

        response = await _post(w, body(), media_type="image/png")
        assert response.status_code == 409
        assert pulled == 0
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_uploads_in_flight_per_user_are_limited(monkeypatch):
    import asyncio

    monkeypatch.setattr(uploads, "MAX_CONCURRENT_UPLOADS_PER_USER", 2)
    user = uuid.uuid4()
    other = uuid.uuid4()
    async with uploads.upload_slot(user):
        async with uploads.upload_slot(user):
            with pytest.raises(uploads.TooManyUploadsInFlightError):
                async with uploads.upload_slot(user):
                    pass
            async with uploads.upload_slot(other):  # another user is not held up
                pass
    async with uploads.upload_slot(user):  # slots are released
        pass
    assert uploads._in_flight == {}
    # ... and through the route: slow bodies hold the slots, the next upload is 429.
    w = await _world()
    try:
        gate = asyncio.Event()

        async def slow():
            await gate.wait()
            yield b"x"

        slow_posts = [
            asyncio.create_task(_post(w, slow(), media_type="image/png")) for _ in range(2)
        ]
        for _ in range(100):
            await asyncio.sleep(0.05)
            if uploads._in_flight.get(w.user.id, 0) == 2:
                break
        refused = await _post(w, PNG, media_type="image/png")
        assert refused.status_code == 429
        gate.set()
        assert [r.status_code for r in await asyncio.gather(*slow_posts)] == [201, 201]
        assert uploads._in_flight == {}
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_the_reaper_never_deletes_an_upload_bound_while_it_runs(monkeypatch):
    """The select saw it pending; a chat frame binds it before the delete runs:
    the delete (still `message_id IS NULL`) leaves it, and its blob stays."""
    import sqlalchemy as sa

    from backend.tests.integration.conftest import SYNC_URL

    w = await _world()
    try:
        info = (await _post(w, PNG, media_type="image/png", name="race.png")).json()
        row = await _row(w, info["attachment_id"])
        store = get_blob_store_for_backend(row.storage_backend)
        async with w.maker() as s:
            message_id = (
                await s.execute(
                    sql_text(
                        "INSERT INTO messages (id, conversation_id, sequence, role, content) "
                        "VALUES (gen_random_uuid(), :c, 1, 'user', '\\x00') RETURNING id"
                    ),
                    {"c": w.conversation_id},
                )
            ).scalar_one()
            await s.execute(
                sql_text("UPDATE message_attachments SET created_at = :t WHERE id = :i"),
                {"t": datetime.now(UTC) - timedelta(hours=30), "i": row.id},
            )
            await s.commit()
        real_delete = uploads.delete

        def bind_then_delete(*args, **kwargs):
            engine = sa.create_engine(SYNC_URL)
            with engine.begin() as conn:
                conn.execute(
                    sa.text("UPDATE message_attachments SET message_id = :m WHERE id = :i"),
                    {"m": message_id, "i": row.id},
                )
            engine.dispose()
            return real_delete(*args, **kwargs)

        monkeypatch.setattr(uploads, "delete", bind_then_delete)
        assert await uploads.reap_expired_pending_uploads() == 0
        monkeypatch.undo()
        kept = await _row(w, info["attachment_id"])
        assert kept is not None and kept.message_id == message_id
        assert store.get(row.object_key)  # the blob is still there
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_validation_refuses_a_strangers_pending_upload():
    w = await _world()
    try:
        mine = uuid.UUID((await _post(w, PNG, media_type="image/png")).json()["attachment_id"])
        async with w.maker() as s:
            stranger = await make_user(s)
            await s.commit()
        with pytest.raises(ValidationError, match="not available"):
            await uploads.validate_pending_uploads(stranger.id, w.conversation_id, [mine])
        # ... while the owner's own validation of the same still-pending id passes.
        assert [
            p.attachment_id
            for p in await uploads.validate_pending_uploads(w.user.id, w.conversation_id, [mine])
        ] == [mine]
    finally:
        await w.engine.dispose()


async def _delete(user, attachment_id):
    async with _client(user) as client:
        return await client.delete(f"/api/conversations/attachments/{attachment_id}")


@pytest.mark.asyncio
async def test_deleting_an_own_pending_upload_is_a_204_and_frees_its_place_and_blob():
    w = await _world()
    try:
        kept = (await _post(w, PNG, media_type="image/png", name="keep.png")).json()
        gone = (await _post(w, PNG, media_type="image/png", name="gone.png")).json()
        row = await _row(w, gone["attachment_id"])
        store = get_blob_store_for_backend(row.storage_backend)
        assert store.get(row.object_key)

        async with w.maker() as s:
            before = await uploads._pending_count(s, w.user.id)
        response = await _delete(w.user, gone["attachment_id"])
        assert response.status_code == 204, response.text
        assert response.content == b""

        async with w.maker() as s:
            assert await uploads._pending_count(s, w.user.id) == before - 1
        assert await _row(w, gone["attachment_id"]) is None
        with pytest.raises(FileNotFoundError):
            store.get(row.object_key)
        # The other upload is untouched.
        assert await _row(w, kept["attachment_id"]) is not None
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_deleting_a_second_time_or_an_unknown_id_is_a_404():
    w = await _world()
    try:
        made = (await _post(w, PNG, media_type="image/png")).json()
        assert (await _delete(w.user, made["attachment_id"])).status_code == 204
        assert (await _delete(w.user, made["attachment_id"])).status_code == 404
        assert (await _delete(w.user, uuid.uuid4())).status_code == 404
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_deleting_another_users_pending_upload_is_a_404_and_leaves_it():
    w = await _world()
    try:
        made = (await _post(w, PNG, media_type="image/png")).json()
        async with w.maker() as s:
            stranger = await make_user(s)
            await s.commit()
        response = await _delete(stranger, made["attachment_id"])
        assert response.status_code == 404
        # The same answer as for an id that does not exist.
        assert response.json() == (await _delete(w.user, uuid.uuid4())).json()
        assert await _row(w, made["attachment_id"]) is not None
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_deleting_an_upload_already_bound_to_a_message_is_a_404():
    w = await _world()
    try:
        made = (await _post(w, PNG, media_type="image/png")).json()
        async with w.maker() as s:
            message_id = (
                await s.execute(
                    sql_text(
                        "INSERT INTO messages (id, conversation_id, sequence, role, content) "
                        "VALUES (gen_random_uuid(), :c, 1, 'user', '\\x00') RETURNING id"
                    ),
                    {"c": w.conversation_id},
                )
            ).scalar_one()
            await s.commit()
        await uploads.bind_pending_uploads(
            user_id=w.user.id,
            conversation_id=w.conversation_id,
            message_id=message_id,
            attachment_ids=[uuid.UUID(made["attachment_id"])],
        )
        assert (await _delete(w.user, made["attachment_id"])).status_code == 404
        row = await _row(w, made["attachment_id"])
        assert row is not None and row.message_id == message_id
        store = get_blob_store_for_backend(row.storage_backend)
        assert store.get(row.object_key)
    finally:
        await w.engine.dispose()
