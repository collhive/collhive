"""Files in and out of a chat turn: the upload rule
in ``backend/api/chat.py``, what the turn hands the model, and how a reply's
delivered files are stored and sent.

Same harness as ``test_turn_error_audit.py`` / ``test_model_refused.py``: the
real chat handler over a scripted socket, the real database, the Supervisor
replaced by a recorder (its tool loop is covered by
``test_environment_files.py`` and ``test_environment_files_persona.py``).
"""

from __future__ import annotations

import base64
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import SupervisorResult
from backend.constants import INLINE_ATTACHMENTS_RETIRED_DETAIL
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AttachmentOrigin,
)
from backend.db.models.conversations import Conversation, Message, MessageAttachment
from backend.db.models.governance import AuditEvent
from backend.environments.context import DeliveredFile, turn_output_collector
from backend.services.attachment_uploads import store_pending_upload
from backend.tests.integration.test_turn_error_audit import (
    ScriptedWebSocket,
    _dev_admin_conversation,
    _drain_background_tasks,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("one_retry_test_doubles", "persona_selection_held_live"),
]

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DEV_TOKEN = "dev"

DXF = b"  0\nSECTION\n  2\nHEADER\n  0\nENDSEC\n" + b"\x01\x02" * 8
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _file(data: bytes, media_type: str, filename: str | None) -> dict:
    item: dict = {"media_type": media_type, "data": _b64(data)}
    if filename is not None:
        item["filename"] = filename
    return item


async def _turn(
    session_factory,
    monkeypatch,
    attachments: list[dict],
    *,
    sandbox_allowed: bool,
    supervisor=None,
    conv_id: uuid.UUID | None = None,
    uploads: list[tuple[bytes, str, str | None]] | None = None,
    upload_ids: list[uuid.UUID] | None = None,
    extra_frame: dict | None = None,
):
    """One turn with the files in *attachments* (``_file`` dicts) and *uploads*
    sent through the upload route first (stored pending, named in
    ``attachment_ids``, *attachments* first); *extra_frame* adds raw frame
    fields. Returns (socket, supervisor kwargs, conv_id)."""
    from backend.api import chat as chat_module

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    if conv_id is None:
        user_id, conv_id = await _dev_admin_conversation(session_factory)
    else:
        user_id = await _conversation_owner(session_factory, conv_id)
    ids = list(upload_ids or [])
    files = [(base64.b64decode(a["data"]), a["media_type"], a.get("filename")) for a in attachments]
    for data, media_type, name in [*files, *(uploads or [])]:
        pending = await store_pending_upload(
            user_id=user_id,
            conversation_id=conv_id,
            media_type=media_type,
            filename=name,
            data=data,
        )
        ids.append(pending.attachment_id)
    calls: list[dict] = []

    async def _run(**kwargs):
        calls.append(kwargs)
        if supervisor is not None:
            return await supervisor(**kwargs)
        return SupervisorResult(response="done")

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run)
    frame = {
        "message": "convert these",
        "conversation_id": str(conv_id),
        **(extra_frame or {}),
    }
    if ids:
        frame["attachment_ids"] = [str(i) for i in ids]
    ws = ScriptedWebSocket(frame)
    with (
        patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)),
        patch(
            "backend.api.chat.conversation_files_allowed", AsyncMock(return_value=sandbox_allowed)
        ),
    ):
        await chat_module._handle_chat(ws, DEV_TOKEN, None)
    await _drain_background_tasks()
    return ws, calls, conv_id


async def _conversation_owner(session_factory, conv_id):
    async with session_factory() as db:
        return (
            await db.execute(select(Conversation.user_id).where(Conversation.id == conv_id))
        ).scalar_one()


async def _attachments(session_factory, conv_id) -> list[MessageAttachment]:
    async with session_factory() as db:
        return list(
            (
                await db.execute(
                    select(MessageAttachment)
                    .join(Message, Message.id == MessageAttachment.message_id)
                    .where(Message.conversation_id == conv_id)
                    .order_by(MessageAttachment.created_at)
                )
            )
            .scalars()
            .all()
        )


# --- the upload rule ---------------------------------------------------------------------------


async def test_a_frame_carrying_inline_attachments_is_refused_and_stores_nothing(
    session_factory, monkeypatch
):
    """The inline base64 field is retired, whatever the file's type
    or the persona: a pre-turn `invalid_input` error, no turn, no rows."""
    for item in (_file(DXF, "application/dxf", "part.dxf"), _file(PNG, "image/png", "p.png")):
        ws, calls, conv_id = await _turn(
            session_factory,
            monkeypatch,
            [],
            sandbox_allowed=True,
            extra_frame={"attachments": [item]},
        )
        assert ws.frames_of_type("error") == [
            {
                "type": "error",
                "code": "invalid_input",
                "detail": INLINE_ATTACHMENTS_RETIRED_DETAIL,
                "retryable": False,
                "wrote_tools": [],
                "skills_changed": False,
                "workspace_daemons_restarted": False,
                "user_message_id": None,
            }
        ]
        assert calls == []
        assert await _attachments(session_factory, conv_id) == []
        async with session_factory() as db:
            assert (
                await db.execute(select(Message).where(Message.conversation_id == conv_id))
            ).first() is None
            assert (
                await db.execute(
                    select(func.count())
                    .select_from(AuditEvent)
                    .where(AuditEvent.conversation_id == conv_id)
                )
            ).scalar_one() == 0


async def test_an_empty_inline_attachments_list_is_harmless(session_factory, monkeypatch):
    ws, calls, _ = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, extra_frame={"attachments": []}
    )
    assert ws.frames_of_type("error") == [] and len(calls) == 1


async def test_an_uploaded_sandbox_only_file_is_refused_without_an_environment_persona(
    session_factory, monkeypatch
):
    ws, calls, conv_id = await _turn(
        session_factory,
        monkeypatch,
        [],
        uploads=[(DXF, "application/dxf", "part.dxf")],
        sandbox_allowed=False,
    )
    [error] = ws.frames_of_type("error")
    assert error["code"] == "invalid_attachment"
    assert "execution environment" in error["detail"]
    assert calls == []
    assert await _attachments(session_factory, conv_id) == []  # still pending, bound to nothing


async def test_an_uploaded_sandbox_only_file_is_bound_with_an_environment_persona(
    session_factory, monkeypatch
):
    ws, calls, conv_id = await _turn(
        session_factory,
        monkeypatch,
        [],
        uploads=[(DXF, "application/dxf", "part.dxf")],
        sandbox_allowed=True,
    )
    assert ws.frames_of_type("error") == []
    assert len(calls) == 1
    [stored] = await _attachments(session_factory, conv_id)
    assert (stored.media_type, stored.filename, stored.byte_size) == (
        "application/dxf",
        "part.dxf",
        len(DXF),
    )
    assert stored.origin == AttachmentOrigin.UPLOAD.value
    assert stored.message_id is not None  # bound to the turn's user message


async def test_the_bytes_of_a_sandbox_only_file_never_reach_the_model(session_factory, monkeypatch):
    """The turn hands the model a name, size and token: no BinaryContent, no
    bytes in the refs — a readable file beside it is passed as before."""
    ws, calls, conv_id = await _turn(
        session_factory,
        monkeypatch,
        [_file(PNG, "image/png", "photo.png")],
        uploads=[(DXF, "application/dxf", "part.dxf")],
        sandbox_allowed=True,
    )
    [kwargs] = calls
    binary = kwargs["attachments"]
    assert [b.media_type for b in binary] == ["image/png"]  # only the readable one
    assert all(DXF not in b.data for b in binary)
    png_ref, dxf_ref = kwargs["attachment_refs"]  # inline files first, then uploads
    assert (dxf_ref.index, dxf_ref.filename, dxf_ref.media_type) == (
        1,
        "part.dxf",
        "application/dxf",
    )
    assert dxf_ref.sandbox_only is True
    assert dxf_ref.data == b"" and dxf_ref.data_available is False
    assert dxf_ref.byte_size == len(DXF)
    assert png_ref.sandbox_only is False and png_ref.data == PNG and png_ref.data_available
    stored = await _attachments(session_factory, conv_id)
    assert [r.attachment_id for r in (png_ref, dxf_ref)] == [s.id for s in stored]


async def test_an_uploaded_readable_file_reaches_the_model_like_an_inline_one(
    session_factory, monkeypatch
):
    ws, calls, _ = await _turn(
        session_factory,
        monkeypatch,
        [],
        uploads=[(PNG, "image/png", "photo.png")],
        sandbox_allowed=False,
    )
    assert ws.frames_of_type("error") == []
    [kwargs] = calls
    assert [b.data for b in kwargs["attachments"]] == [PNG]
    assert kwargs["attachment_refs"][0].data == PNG


async def test_with_only_a_sandbox_only_upload_the_turn_still_carries_refs(
    session_factory, monkeypatch
):
    ws, calls, _ = await _turn(
        session_factory,
        monkeypatch,
        [],
        uploads=[(DXF, "application/dxf", "part.dxf")],
        sandbox_allowed=True,
    )
    [kwargs] = calls
    assert not kwargs["attachments"]
    assert len(kwargs["attachment_refs"]) == 1


async def test_files_sent_together_stay_within_five(session_factory, monkeypatch):
    text_files = [_file(b"x", "text/plain", f"{i}.txt") for i in range(3)]
    ws, calls, conv_id = await _turn(
        session_factory,
        monkeypatch,
        text_files,
        uploads=[(b"x", "application/dxf", f"{i}.dxf") for i in range(2)],
        sandbox_allowed=True,
    )
    assert ws.frames_of_type("error") == [] and len(calls) == 1
    ws, calls, _ = await _turn(
        session_factory,
        monkeypatch,
        text_files,
        uploads=[(b"x", "application/dxf", f"{i}.dxf") for i in range(3)],
        sandbox_allowed=True,
    )
    [error] = ws.frames_of_type("error")
    assert error["code"] == "invalid_attachment" and "Too many attachments" in error["detail"]
    assert calls == []


async def test_an_earlier_attachment_is_offered_after_this_turns_when_there_is_an_environment(
    session_factory, monkeypatch
):
    _, _, conv_id = await _turn(
        session_factory,
        monkeypatch,
        [],
        uploads=[(DXF, "application/dxf", "old.dxf")],
        sandbox_allowed=True,
    )
    ws, calls, _ = await _turn(
        session_factory,
        monkeypatch,
        [_file(PNG, "image/png", "new.png")],
        sandbox_allowed=True,
        conv_id=conv_id,
    )
    refs = calls[0]["attachment_refs"]
    assert [(r.index, r.filename, r.earlier_turn) for r in refs] == [
        (0, "new.png", False),
        (1, "old.dxf", True),
    ]
    earlier = refs[1]
    assert earlier.data == b"" and earlier.data_available is False
    assert earlier.attachment_id is not None and earlier.byte_size == len(DXF)

    ws, calls, _ = await _turn(
        session_factory,
        monkeypatch,
        [_file(PNG, "image/png", "again.png")],
        sandbox_allowed=False,
        conv_id=conv_id,
    )
    assert [r.filename for r in calls[0]["attachment_refs"]] == ["again.png"]


# --- binding pending uploads --------------------------------------------------------------------


async def _pending(session_factory, conv_id, data=b"hello", media_type="text/plain", name="a.txt"):
    owner = await _conversation_owner(session_factory, conv_id)
    return (
        await store_pending_upload(
            user_id=owner, conversation_id=conv_id, media_type=media_type, filename=name, data=data
        )
    ).attachment_id


async def test_an_uploaded_file_cannot_be_bound_twice(session_factory, monkeypatch):
    _, conv_id = await _dev_admin_conversation(session_factory)
    attachment_id = await _pending(session_factory, conv_id)
    ws, calls, _ = await _turn(
        session_factory,
        monkeypatch,
        [],
        sandbox_allowed=False,
        conv_id=conv_id,
        upload_ids=[attachment_id],
    )
    assert ws.frames_of_type("error") == [] and len(calls) == 1
    ws, calls, _ = await _turn(
        session_factory,
        monkeypatch,
        [],
        sandbox_allowed=False,
        conv_id=conv_id,
        upload_ids=[attachment_id],
    )
    [error] = ws.frames_of_type("error")
    assert error["code"] == "invalid_attachment"
    assert calls == []
    bound = [a for a in await _attachments(session_factory, conv_id) if a.id == attachment_id]
    assert len(bound) == 1  # still on the first message only


async def test_someone_elses_upload_id_is_refused(session_factory, monkeypatch):
    from backend.tests.integration.test_conversation_persona_repick import _make_user

    stranger = await _make_user(session_factory)
    theirs = (
        await store_pending_upload(
            user_id=stranger.id,
            conversation_id=None,
            media_type="text/plain",
            filename="s.txt",
            data=b"secret",
        )
    ).attachment_id
    ws, calls, conv_id = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, upload_ids=[theirs]
    )
    [error] = ws.frames_of_type("error")
    assert error["code"] == "invalid_attachment"
    assert calls == []
    assert await _attachments(session_factory, conv_id) == []


async def test_an_upload_made_for_another_conversation_is_refused(session_factory, monkeypatch):
    _, other_conv = await _dev_admin_conversation(session_factory)
    attachment_id = await _pending(session_factory, other_conv)
    ws, calls, conv_id = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, upload_ids=[attachment_id]
    )
    assert [e["code"] for e in ws.frames_of_type("error")] == ["invalid_attachment"]
    assert calls == []


async def test_an_upload_made_before_the_conversation_binds_to_a_new_one(
    session_factory, monkeypatch
):
    from backend.auth.dev import get_or_create_dev_admin

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    async with session_factory() as db:
        user = await get_or_create_dev_admin(db)
    pending = await store_pending_upload(
        user_id=user.id, conversation_id=None, media_type="text/plain", filename="n.txt", data=b"n"
    )
    ws, calls, conv_id = await _turn(
        session_factory,
        monkeypatch,
        [],
        sandbox_allowed=False,
        conv_id=(await _dev_admin_conversation(session_factory))[1],
        upload_ids=[pending.attachment_id],
    )
    assert ws.frames_of_type("error") == [] and len(calls) == 1
    [stored] = await _attachments(session_factory, conv_id)
    assert stored.id == pending.attachment_id and stored.conversation_id == conv_id


async def test_attachment_ids_that_are_not_ids_are_refused(session_factory, monkeypatch):
    from backend.api import chat as chat_module

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    _, conv_id = await _dev_admin_conversation(session_factory)
    ws = ScriptedWebSocket(
        {"message": "hi", "conversation_id": str(conv_id), "attachment_ids": ["nope"]}
    )
    sup = MagicMock()
    sup.run = AsyncMock(return_value=SupervisorResult(response="x"))
    with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
        await chat_module._handle_chat(ws, DEV_TOKEN, None)
    await _drain_background_tasks()
    assert [e["code"] for e in ws.frames_of_type("error")] == ["invalid_input"]


# --- the reply's files ---------------------------------------------------------------------------


def _delivering(*files: DeliveredFile):
    async def run(**kwargs):
        collector = turn_output_collector.get()
        assert collector is not None  # the turn set one
        collector.files.extend(files)
        return SupervisorResult(response="Here are your files.")

    return run


async def test_delivered_files_are_stored_with_the_reply_and_sent_in_the_response_frame(
    session_factory, monkeypatch
):
    ws, calls, conv_id = await _turn(
        session_factory,
        monkeypatch,
        [],
        sandbox_allowed=True,
        supervisor=_delivering(
            DeliveredFile("plan.svg", "image/svg+xml", SVG),
            DeliveredFile("chart.png", "image/png", PNG),
        ),
    )

    [response] = ws.frames_of_type("response")
    assert response["content"] == "Here are your files."
    files = response["files"]
    assert [(f["filename"], f["media_type"], f["byte_size"]) for f in files] == [
        ("plan.svg", "image/svg+xml", len(SVG)),
        ("chart.png", "image/png", len(PNG)),
    ]
    stored = await _attachments(session_factory, conv_id)
    assert {str(s.id) for s in stored} == {f["id"] for f in files}
    assert {s.origin for s in stored} == {AttachmentOrigin.SANDBOX_OUTPUT.value}
    async with session_factory() as db:
        reply = (
            await db.execute(
                select(Message).where(
                    Message.conversation_id == conv_id, Message.role == "assistant"
                )
            )
        ).scalar_one()
    assert {s.message_id for s in stored} == {reply.id}  # the REPLY's attachments
    # The raster image is NOT also sent as a tool_image (clients fetch the download route).
    assert ws.frames_of_type("tool_image") == []


async def test_a_reply_without_files_has_an_empty_files_list(session_factory, monkeypatch):
    ws, _, conv_id = await _turn(session_factory, monkeypatch, [], sandbox_allowed=False)
    [response] = ws.frames_of_type("response")
    assert response["files"] == []
    assert await _attachments(session_factory, conv_id) == []


async def test_files_delivered_before_a_failed_turn_are_kept_with_the_error_reply(
    session_factory, monkeypatch
):
    async def fails(**kwargs):
        collector = turn_output_collector.get()
        collector.files.append(DeliveredFile("partial.txt", "text/plain", b"half"))
        raise RuntimeError("the model broke after the tool delivered a file")

    ws, _, conv_id = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=True, supervisor=fails
    )
    [error] = ws.frames_of_type("error")
    assert error["code"] == "internal_error"
    [stored] = await _attachments(session_factory, conv_id)
    assert (stored.filename, stored.origin) == ("partial.txt", "sandbox_output")


async def test_each_turn_has_its_own_collector(session_factory, monkeypatch):
    seen: list[object] = []

    async def record(**kwargs):
        collector = turn_output_collector.get()
        seen.append(collector)
        return SupervisorResult(response="ok")

    await _turn(session_factory, monkeypatch, [], sandbox_allowed=False, supervisor=record)
    await _turn(session_factory, monkeypatch, [], sandbox_allowed=False, supervisor=record)
    assert len(seen) == 2 and seen[0] is not seen[1]
    assert turn_output_collector.get() is None  # reset when the turn ended


async def test_a_bind_that_fails_leaves_no_orphan_prompt(session_factory, monkeypatch):
    """The prompt is stored before binding; when the bind then fails (a racing
    bind took the file), the prompt is taken back — no message, no count."""
    _, conv_id = await _dev_admin_conversation(session_factory)
    attachment_id = await _pending(session_factory, conv_id)

    async def failing_bind(**kwargs):
        from backend.services.errors import ValidationError

        raise ValidationError("An attached file is not available (already sent, or expired).")

    with patch("backend.api.chat.bind_pending_uploads", failing_bind):
        ws, calls, _ = await _turn(
            session_factory,
            monkeypatch,
            [_file(PNG, "image/png", "inline.png")],
            sandbox_allowed=False,
            conv_id=conv_id,
            upload_ids=[attachment_id],
        )
    assert [e["code"] for e in ws.frames_of_type("error")] == ["invalid_attachment"]
    assert calls == []
    async with session_factory() as db:
        messages = (
            (await db.execute(select(Message).where(Message.conversation_id == conv_id)))
            .scalars()
            .all()
        )
        conversation = await db.get(Conversation, conv_id)
    assert messages == []
    assert conversation.message_count == 0
    assert await _attachments(session_factory, conv_id) == []  # the inline file went with it
