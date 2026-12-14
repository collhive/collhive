# ruff: noqa: F811, F401
"""The Admin Assistant's files over REST: upload, download, discard and the
rules around them - ownership on every use, the size limits, encryption at rest, the live cap, the
retention reaper, a reset deleting everything, and what the history tells the model."""

from __future__ import annotations

import pytest
from sqlalchemy import select, update

from backend.constants import ADMIN_CHAT_FILE_MAX_BYTES, ADMIN_CHAT_FILE_MAX_LIVE
from backend.db.models.admin_chat import AdminChatFile
from backend.services import admin_chat, admin_chat_files
from backend.services.errors import NotFoundError, ValidationError
from backend.tests.fixtures.definition_source_app import (
    admin,
    client_for,
    db,
    make_app,
)
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.asyncio

FILES = "/api/admin/agent/files"
CSV = b"id,total\n1,41\n"


def _multipart(name="totals.csv", data=CSV, content_type="text/csv"):
    return {"file": (name, data, content_type)}


async def test_an_upload_is_stored_encrypted_and_returns_its_token_not_its_bytes(db, admin):
    async with client_for(make_app(admin)) as client:
        out = await client.post(FILES, files=_multipart())
    assert out.status_code == 201, out.text
    body = out.json()
    assert body["token"] == "<attachment:1>" and body["number"] == 1
    assert (body["name"], body["content_type"], body["size"]) == (
        "totals.csv",
        "text/csv",
        len(CSV),
    )
    assert body["direction"] == "upload" and body["expired"] is False
    assert "data" not in body
    row = (await db.execute(select(AdminChatFile))).scalar_one()
    assert row.data is not None and CSV not in bytes(row.data), "ciphertext at rest"
    assert row.message_id is None, "pending until a prompt carries it"


async def test_numbers_are_per_conversation_and_a_sent_one_is_never_reused(db, admin):
    me = make_actor(admin)
    first = await admin_chat_files.store_upload(me.id, "a.txt", b"a")
    second = await admin_chat_files.store_upload(me.id, "b.txt", b"b")
    assert (first.number, second.number) == (1, 2)
    assert await admin_chat_files.discard_upload(me.id, second.id) is True
    third = await admin_chat_files.store_upload(me.id, "c.txt", b"c")
    # The discarded file was never sent, so the model never saw its token: the number is free.
    assert third.number == 2
    other = make_actor(await make_user(db, is_admin=True))
    theirs = await admin_chat_files.store_upload(other.id, "t.txt", b"t")
    assert theirs.number == 1, "another admin's conversation numbers from 1"


async def test_the_upload_limits_match_the_ui_routes_style(db, admin):
    async with client_for(make_app(admin)) as client:
        big = await client.post(
            FILES, files=_multipart("big.bin", b"x" * (ADMIN_CHAT_FILE_MAX_BYTES + 1))
        )
        assert big.status_code == 413
        assert big.json()["detail"]["code"] == "file_too_large"
        not_multipart = await client.post(
            FILES, content=b"raw", headers={"content-type": "text/plain"}
        )
        assert not_multipart.status_code == 422
        no_file = await client.post(FILES, data={"x": "y"})
        assert no_file.status_code == 422
        fits = await client.post(
            FILES, files=_multipart("edge.bin", b"x" * ADMIN_CHAT_FILE_MAX_BYTES)
        )
        assert fits.status_code == 201, fits.text[:200]
    assert (await db.execute(select(AdminChatFile.id))).all(), "the one that fits is stored"


async def test_a_conversation_holds_a_bounded_number_of_files(db, admin):
    me = make_actor(admin)
    for index in range(ADMIN_CHAT_FILE_MAX_LIVE):
        await admin_chat_files.store_upload(me.id, f"f{index}.txt", b"x")
    with pytest.raises(ValidationError, match=str(ADMIN_CHAT_FILE_MAX_LIVE)):
        await admin_chat_files.store_upload(me.id, "one-too-many.txt", b"x")


async def test_an_unsafe_name_is_reduced_to_a_file_name(db, admin):
    me = make_actor(admin)
    stored = await admin_chat_files.store_upload(me.id, "../../etc/pass‮wd\x00.txt", b"x")
    assert "/" not in stored.name and ".." not in stored.name and "\x00" not in stored.name


async def test_a_file_is_downloaded_by_its_owner_only_and_always_as_an_attachment(db, admin):
    other = await make_user(db, is_admin=True)
    async with client_for(make_app(admin)) as mine, client_for(make_app(other)) as theirs:
        file = (
            await mine.post(
                FILES, files=_multipart("page.html", b"<script>1</script>", "text/html")
            )
        ).json()
        got = await mine.get(f"{FILES}/{file['id']}")
        assert got.status_code == 200 and got.content == b"<script>1</script>"
        assert got.headers["content-type"] == "application/octet-stream"
        assert got.headers["content-disposition"].startswith("attachment;")
        assert got.headers["x-content-type-options"] == "nosniff"
        assert (await theirs.get(f"{FILES}/{file['id']}")).status_code == 404
        assert (await theirs.delete(f"{FILES}/{file['id']}")).status_code == 404
        assert (await mine.delete(f"{FILES}/{file['id']}")).status_code == 204
        assert (await mine.get(f"{FILES}/{file['id']}")).status_code == 404


async def test_the_routes_are_admin_only(db):
    user = await make_user(db)
    async with client_for(make_app(user, admin=False)) as client:
        assert (await client.post(FILES, files=_multipart())).status_code in (401, 403)
        assert (await client.get(f"{FILES}/{user.id}")).status_code in (401, 403)


async def test_a_sent_upload_is_part_of_the_history_the_model_reads_and_cannot_be_discarded(
    db, admin
):
    me = make_actor(admin)
    file = await admin_chat_files.store_upload(me.id, "totals.csv", CSV, "text/csv")
    message_id = await admin_chat.persist_user_message(me.id, "Please import this")
    await admin_chat_files.link_uploads(me.id, message_id, [file.id])
    await admin_chat.persist_assistant_message(me.id, "Done.")

    history = await admin_chat.load_history_for_llm(me.id)
    user_turn = next(m for m in history if m["role"] == "user")
    assert user_turn["content"].startswith("Please import this")
    assert "<attachment:1> totals.csv (text/csv" in user_turn["content"]
    assert CSV.decode() not in user_turn["content"]
    assert await admin_chat_files.discard_upload(me.id, file.id) is False

    conversation = await admin_chat.get_conversation_with_messages(me.id)
    (shown,) = [m.files for m in conversation.messages if m.role == "user"]
    assert [(f.token, f.name, f.direction) for f in shown] == [
        ("<attachment:1>", "totals.csv", "upload")
    ]
    with pytest.raises(ValidationError):  # already sent: it cannot be attached again
        await admin_chat_files.link_uploads(me.id, message_id, [file.id])


async def test_only_pending_uploads_of_the_admin_can_be_attached_to_a_prompt(db, admin):
    me = make_actor(admin)
    other = make_actor(await make_user(db, is_admin=True))
    theirs = await admin_chat_files.store_upload(other.id, "t.txt", b"t")
    produced = await admin_chat_files.store_download(me.id, "out.zip", b"z")
    for ids in ([theirs.id], [produced.id], [theirs.id, produced.id]):
        with pytest.raises(ValidationError):
            await admin_chat_files.validate_uploads(me.id, ids)
    mine = await admin_chat_files.store_upload(me.id, "m.txt", b"m")
    assert [f.id for f in await admin_chat_files.validate_uploads(me.id, [mine.id])] == [mine.id]
    too_many = [mine.id] * 2 + [
        (await admin_chat_files.store_upload(me.id, f"{i}.t", b"x")).id for i in range(10)
    ]
    with pytest.raises(ValidationError, match="at most"):
        await admin_chat_files.validate_uploads(me.id, too_many)


async def test_retention_drops_the_bytes_and_keeps_the_chip(db, admin):
    me = make_actor(admin)
    file = await admin_chat_files.store_upload(me.id, "old.csv", CSV)
    assert await admin_chat_files.expire_files() == 0, "a fresh file is kept"
    await db.execute(
        update(AdminChatFile).values(
            expires_at=AdminChatFile.created_at - __import__("datetime").timedelta(seconds=1)
        )
    )
    assert await admin_chat_files.expire_files() == 1
    assert await admin_chat_files.expire_files() == 0
    row = (await db.execute(select(AdminChatFile))).scalar_one()
    assert row.data is None and row.name == "old.csv"
    with pytest.raises(NotFoundError, match="retention"):
        await admin_chat_files.resolve(me.id, file.token)
    with pytest.raises(NotFoundError, match="retention"):
        await admin_chat_files.content(me.id, file.id)
    message_id = await admin_chat.persist_user_message(me.id, "hi")
    # An expired file cannot be attached to a new prompt; one already sent shows as expired.
    with pytest.raises(ValidationError):
        await admin_chat_files.link_uploads(me.id, message_id, [file.id])


async def test_a_reset_deletes_every_file_and_a_new_conversation_starts_at_one(db, admin):
    me = make_actor(admin)
    old = await admin_chat_files.store_upload(me.id, "old.csv", CSV)
    await admin_chat.reset_conversation(me.id)
    assert (await db.execute(select(AdminChatFile.id))).all() == []
    with pytest.raises(NotFoundError):
        await admin_chat_files.resolve(me.id, old.token)
    fresh = await admin_chat_files.store_upload(me.id, "new.csv", b"n")
    assert fresh.number == 1 and fresh.id != old.id
    # The old file's id grants nothing in the new conversation.
    with pytest.raises(NotFoundError):
        await admin_chat_files.content(me.id, old.id)


async def test_a_scrub_of_the_conversation_reaches_its_rolling_summary(db, admin, caplog):
    import logging

    from backend.services._admin_chat_persistence import get_or_create_admin_conversation
    from backend.services._conversations_crypto import (
        decrypt_message_content,
        encrypt_message_content,
    )

    me = make_actor(admin)
    secret = "sk-live-correct-horse-9876"
    conv = await get_or_create_admin_conversation(db, me.id)
    conv.rolling_summary = await encrypt_message_content(db, f"The admin gave {secret}.", me.id)
    conv.summary_through_sequence = 1
    await db.flush()
    assert await admin_chat.scrub_conversation(me.id, [secret]) == 1
    await db.refresh(conv)
    assert await decrypt_message_content(db, conv.rolling_summary, me.id) == (
        "The admin gave [secret removed]."
    )

    # An unreadable summary is logged, never silently skipped - and the log has no value.
    conv.rolling_summary = b"not ciphertext"
    await db.flush()
    with caplog.at_level(logging.WARNING):
        await admin_chat.scrub_conversation(me.id, [secret])
    assert any("rolling summary" in r.getMessage() for r in caplog.records)
    assert secret not in caplog.text


async def test_the_stored_partial_tail_cut_is_for_debug_payload_events_only(db, admin):
    from sqlalchemy import select as sa_select

    from backend.db.models.admin_chat import AdminChatMessage

    me = make_actor(admin)
    secret = "sk-live-correct-horse-9876"
    text = ("y" * 480 + secret)[:500]  # exactly 500 characters, ending inside the secret
    await admin_chat.persist_user_message(me.id, "hi")
    await admin_chat.persist_assistant_message(
        me.id,
        "ok",
        trace_events=[
            {"event_type": "admin_confirm", "payload": {"card": text}},
            {"event_type": "llm_response_payload", "payload": {"content": text}},
        ],
    )
    await admin_chat.scrub_conversation(me.id, [secret])
    row = (
        await db.execute(
            sa_select(AdminChatMessage).where(AdminChatMessage.trace_events.is_not(None))
        )
    ).scalar_one()
    await db.refresh(row)
    confirm, debug = row.trace_events
    assert confirm["payload"]["card"] == text, "an ordinary event is never cut"
    assert debug["payload"]["content"].endswith("[secret removed]")
    assert secret[:6] not in debug["payload"]["content"]
