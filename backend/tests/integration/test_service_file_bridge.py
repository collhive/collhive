"""The file bridge of a service call, through the chat dispatch
chokepoint with the sandbox runner faked: a service reads the conversation's
attachments by token, sends files back as chat attachments, and no file bytes
reach a trace, audit row, card or the model's result. The real-image
counterpart is ``test_service_file_bridge_docker.py``."""

from __future__ import annotations

import base64
import json
import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.exceptions import TurnPausedError
from backend.agents.resume import TurnGathered, turn_gathered
from backend.constants import (
    ENVIRONMENT_OUTPUT_MAX_FILES,
    SERVICE_CALL_FILES_MAX_BYTES,
)
from backend.conversations.attachments import AttachmentRef
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.conversations import Conversation
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.environments.context import (
    DeliveredFile,
    OutputCollector,
    SessionOwner,
    output_collector,
    session_owner,
)
from backend.environments.service_dispatch import ServiceCallError
from backend.services._conversations_persistence import (
    persist_message_attachments,
    persist_user_message,
)
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    drive,
    file_tool_spec,
    make_service_world,
    ok_response,
    use_service_runner,
)
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
TOKEN = "<attachment:0>"
CONTENT = b"Quarterly numbers: 41, 42, 43\n"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest_asyncio.fixture
async def db():
    from backend.tests.integration.conftest import _current_test_session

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


@pytest.fixture(autouse=True)
def _no_admin_audit_writes():
    with patch("backend.services.tool_services.write_admin_action"):
        yield


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


async def _world(db, runner, *, read_only=False):
    return await make_service_world(
        db, runner, tools=[file_tool_spec("upload", read_only=read_only)]
    )


async def _conversation_with_file(db, user, data: bytes = CONTENT, name="report.txt"):
    """A conversation of *user* whose first message carries one attachment; the
    `AttachmentRef` the turn would build for it."""
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    message = await persist_user_message(db, conv, "see the attached file")
    (att,) = await persist_message_attachments(db, message, [(data, "text/plain", name)], user.id)
    ref = AttachmentRef(
        index=0,
        media_type="text/plain",
        data=data,
        filename=name,
        attachment_id=att.id,
        data_available=True,
        byte_size=len(data),
    )
    return conv, att, ref


async def _events(db, audit_event_id) -> list[AgentTraceEvent]:
    await drain_pending_writes()
    return list(
        (
            await db.execute(
                select(AgentTraceEvent)
                .where(AgentTraceEvent.audit_event_id == audit_event_id)
                .order_by(AgentTraceEvent.sequence)
            )
        )
        .scalars()
        .all()
    )


async def _everything_recorded(db, audit_event_id) -> str:
    """Every trace payload and audit step of the call, as one string."""
    events = await _events(db, audit_event_id)
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep).where(
                    AuditToolCallStep.audit_tool_call_id == audit_event_id
                )
            )
        )
        .scalars()
        .all()
    )
    return json.dumps(
        [e.payload for e in events] + [[s.response_summary, s.arguments] for s in steps],
        default=str,
    )


def _echo_file(request) -> Any:
    """A service that reads the file it is given and reports its size."""
    payload = request.payload
    entry = payload["files"][payload["args"]["file"]]
    data = base64.b64decode(entry["data"])
    return ok_response({"read": len(data), "name": entry["name"], "arg": payload["args"]["file"]})


def _sending(files: list[dict[str, Any]], result: Any = "done"):
    def handler(request):
        return ok_response(result, files=files)

    return handler


# --- reading -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_service_reads_an_uploaded_attachment_by_its_token(db, runner):
    world = await _world(db, runner)
    conv, _att, ref = await _conversation_with_file(db, world.user)
    runner.call_handler = _echo_file
    audit_event_id = uuid.uuid4()
    with session_owner(SessionOwner(conversation_id=conv.id)):
        result = await drive(
            world,
            db,
            {"file": TOKEN, "folder": "/inbox"},
            tool="upload",
            audit_event_id=audit_event_id,
            attachment_refs=[ref],
        )
    assert result == {"read": len(CONTENT), "name": "report.txt", "arg": TOKEN}
    (payload,) = runner.payloads()
    # The argument stays the token; the bytes travel in the files map beside it.
    assert payload["args"] == {"file": TOKEN, "folder": "/inbox"}
    assert payload["files"] == {
        TOKEN: {
            "name": "report.txt",
            "content_type": "text/plain",
            "size": len(CONTENT),
            "data": _b64(CONTENT),
        }
    }
    assert payload["limits"]["max_files_bytes"] == SERVICE_CALL_FILES_MAX_BYTES
    (row,) = [
        e for e in await _events(db, audit_event_id) if e.event_type == TraceEventType.SERVICE_CALL
    ]
    assert row.payload["files_read"] == [
        {"token": TOKEN, "name": "report.txt", "size": len(CONTENT)}
    ]
    assert "files_sent" not in row.payload


@pytest.mark.asyncio
async def test_a_file_delivered_earlier_in_the_conversation_can_be_read_too(db, runner):
    world = await _world(db, runner)
    conv, att, _ref = await _conversation_with_file(db, world.user)
    earlier = AttachmentRef(
        index=3,
        media_type="text/plain",
        data=b"",
        filename="report.txt",
        attachment_id=att.id,
        data_available=False,  # an earlier turn's file: its bytes are not held
        earlier_turn=True,
    )
    runner.call_handler = _echo_file
    with session_owner(SessionOwner(conversation_id=conv.id)):
        result = await drive(
            world, db, {"file": "<attachment:3>"}, tool="upload", attachment_refs=[earlier]
        )
    assert result["read"] == len(CONTENT)


@pytest.mark.asyncio
async def test_a_call_without_a_token_carries_no_files(db, runner):
    world = await _world(db, runner)
    await drive(world, db, {"file": "just text", "folder": "x"}, tool="upload")
    assert "files" not in runner.payloads()[0]


@pytest.mark.asyncio
async def test_a_token_that_names_no_attachment_is_refused_like_the_generic_path(db, runner):
    world = await _world(db, runner)
    conv, _att, ref = await _conversation_with_file(db, world.user)
    with session_owner(SessionOwner(conversation_id=conv.id)):
        with pytest.raises(ModelRetry) as exc:
            await drive(world, db, {"file": "<attachment:9>"}, tool="upload", attachment_refs=[ref])
    assert "'file'" in str(exc.value) and "<attachment:0>" in str(exc.value)
    assert runner.calls.count("call") == 0
    with pytest.raises(ModelRetry, match="No attachments were provided"):
        await drive(world, db, {"file": TOKEN}, tool="upload")


@pytest.mark.asyncio
async def test_another_users_attachment_is_refused_before_dispatch(db, runner):
    world = await _world(db, runner)
    other = await make_user(db)
    _other_conv, other_att, _ = await _conversation_with_file(db, other, b"someone else's file")
    mine, _mine_att, _ = await _conversation_with_file(db, world.user)
    foreign = AttachmentRef(
        index=0,
        media_type="text/plain",
        data=b"someone else's file",
        filename="theirs.txt",
        attachment_id=other_att.id,
        data_available=True,
    )
    with session_owner(SessionOwner(conversation_id=mine.id)):
        with pytest.raises(ModelRetry, match="not an attachment of this conversation"):
            await drive(world, db, {"file": TOKEN}, tool="upload", attachment_refs=[foreign])
    assert runner.calls.count("call") == 0


@pytest.mark.asyncio
async def test_another_conversations_attachment_of_the_same_user_is_refused(db, runner):
    world = await _world(db, runner)
    first, _a, _r = await _conversation_with_file(db, world.user)
    second, second_att, _ = await _conversation_with_file(db, world.user, b"other conversation")
    stray = AttachmentRef(
        index=0,
        media_type="text/plain",
        data=b"other conversation",
        filename="x.txt",
        attachment_id=second_att.id,
        data_available=True,
    )
    with session_owner(SessionOwner(conversation_id=first.id)):
        with pytest.raises(ModelRetry, match="not an attachment of this conversation"):
            await drive(world, db, {"file": TOKEN}, tool="upload", attachment_refs=[stray])


@pytest.mark.asyncio
async def test_an_automation_run_has_no_attachments_to_read(db, runner):
    world = await _world(db, runner)
    with session_owner(SessionOwner(automation_run_id=uuid.uuid4())):
        with pytest.raises(ModelRetry, match="No attachments were provided"):
            await drive(world, db, {"file": TOKEN}, tool="upload")


@pytest.mark.asyncio
async def test_a_file_over_the_calls_read_budget_is_refused_by_name(db, runner):
    world = await _world(db, runner)
    big = b"x" * (SERVICE_CALL_FILES_MAX_BYTES + 1)
    conv, _att, ref = await _conversation_with_file(db, world.user, big, "huge.bin")
    with session_owner(SessionOwner(conversation_id=conv.id)):
        with pytest.raises(ModelRetry) as exc:
            await drive(world, db, {"file": TOKEN}, tool="upload", attachment_refs=[ref])
    assert "huge.bin" in str(exc.value) and "16 MB" in str(exc.value)
    assert runner.calls.count("call") == 0


# --- sending -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_file_a_service_sends_is_delivered_into_the_turns_collector(db, runner):
    world = await _world(db, runner)
    sent = b"id,total\n1,41\n"
    runner.call_handler = _sending(
        [{"name": "../totals.csv", "content_type": "text/csv", "data": _b64(sent)}],
        result={"rows": 1},
    )
    collector = OutputCollector()
    audit_event_id = uuid.uuid4()
    with output_collector(collector):
        result = await drive(
            world, db, {"file": "free text"}, tool="upload", audit_event_id=audit_event_id
        )
    assert [(f.name, f.media_type, f.data) for f in collector.files] == [
        ("totals.csv", "text/csv", sent)
    ]
    # The model reads what was delivered, by name and size - never the bytes.
    assert result["result"] == {"rows": 1}
    assert result["delivered_files"] == [
        {"name": "totals.csv", "size": len(sent), "content_type": "text/csv"}
    ]
    assert "totals.csv" in result["note"] and "Delivered" in result["note"]
    (row,) = [
        e for e in await _events(db, audit_event_id) if e.event_type == TraceEventType.SERVICE_CALL
    ]
    assert row.payload["files_sent"] == [
        {"name": "totals.csv", "size": len(sent), "content_type": "text/csv"}
    ]


@pytest.mark.asyncio
async def test_a_call_that_sends_no_file_returns_its_result_unwrapped(db, runner):
    world = await _world(db, runner)
    runner.call_handler = lambda request: ok_response({"plain": True})
    with output_collector(OutputCollector()):
        assert await drive(world, db, {"file": "t"}, tool="upload") == {"plain": True}


@pytest.mark.asyncio
async def test_an_oversize_sent_file_fails_the_call_naming_it_and_delivers_nothing(db, runner):
    world = await _world(db, runner)
    huge = base64.b64encode(b"x" * (SERVICE_CALL_FILES_MAX_BYTES + 1)).decode()
    runner.call_handler = _sending(
        [{"name": "ok.txt", "data": _b64(b"fine")}, {"name": "huge.bin", "data": huge}]
    )
    collector = OutputCollector()
    audit_event_id = uuid.uuid4()
    with output_collector(collector):
        with pytest.raises(ServiceCallError) as exc:
            await drive(world, db, {"file": "t"}, tool="upload", audit_event_id=audit_event_id)
    text = str(exc.value)
    assert "huge.bin" in text and "16 MB" in text and "no file was delivered" in text.lower()
    assert collector.files == []
    (row,) = [
        e for e in await _events(db, audit_event_id) if e.event_type == TraceEventType.SERVICE_CALL
    ]
    assert row.payload["outcome"] == "files_refused" and "files_sent" not in row.payload


@pytest.mark.asyncio
async def test_a_turn_with_no_file_room_left_refuses_a_sent_file(db, runner):
    world = await _world(db, runner)
    runner.call_handler = _sending([{"name": "late.txt", "data": _b64(b"x")}])
    full = OutputCollector(
        files=[DeliveredFile("n.txt", "text/plain", b"x")] * ENVIRONMENT_OUTPUT_MAX_FILES
    )
    with output_collector(full):
        with pytest.raises(ServiceCallError, match="late.txt"):
            await drive(world, db, {"file": "t"}, tool="upload")
    assert len(full.files) == ENVIRONMENT_OUTPUT_MAX_FILES


@pytest.mark.asyncio
async def test_a_failed_call_delivers_no_file_even_if_its_document_carries_one(db, runner):
    from backend.tests.fixtures.service_calls import failure_response

    world = await _world(db, runner)
    runner.call_handler = lambda request: failure_response(
        "tool_error", message="nope", files=[{"name": "a.txt", "data": _b64(b"x")}]
    )
    collector = OutputCollector()
    with output_collector(collector):
        with pytest.raises(ServiceCallError):
            await drive(world, db, {"file": "t"}, tool="upload", tool_error_policy="terminate")
    assert collector.files == []


@pytest.mark.asyncio
async def test_a_service_that_sends_a_file_outside_any_turn_is_refused(db, runner):
    world = await _world(db, runner)
    runner.call_handler = _sending([{"name": "a.txt", "data": _b64(b"x")}])
    with pytest.raises(ServiceCallError, match="nowhere"):
        await drive(world, db, {"file": "t"}, tool="upload")


# --- no bytes anywhere -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_file_byte_reaches_a_trace_an_audit_row_or_the_model(db, runner):
    world = await _world(db, runner)
    conv, _att, ref = await _conversation_with_file(db, world.user, b"CONFIDENTIAL-READ-BYTES")
    sent = b"CONFIDENTIAL-SENT-BYTES"

    def handler(request):
        return ok_response("done", files=[{"name": "out.txt", "data": _b64(sent)}])

    runner.call_handler = handler
    audit_event_id = uuid.uuid4()
    with session_owner(SessionOwner(conversation_id=conv.id)), output_collector(OutputCollector()):
        result = await drive(
            world,
            db,
            {"file": TOKEN, "folder": "/f"},
            tool="upload",
            audit_event_id=audit_event_id,
            attachment_refs=[ref],
        )
    recorded = await _everything_recorded(db, audit_event_id)
    shown = json.dumps(result)
    for needle in (
        "CONFIDENTIAL-READ-BYTES",
        "CONFIDENTIAL-SENT-BYTES",
        _b64(b"CONFIDENTIAL-READ-BYTES"),
        _b64(sent),
    ):
        assert needle not in recorded and needle not in shown
    # What is recorded: the token as the model wrote it, and names and sizes.
    assert TOKEN in recorded and "out.txt" in recorded


# --- the ask-before-running confirm card -------------------------------------------


async def _noop() -> None:
    return None


@pytest.mark.asyncio
async def test_a_file_tool_that_is_not_read_only_asks_first_and_the_card_holds_the_token(
    db, runner
):
    world = await _world(db, runner, read_only=False)
    conv, _att, ref = await _conversation_with_file(db, world.user, b"CARD-SECRET-BYTES")
    record = TurnGathered(can_pause=True, checkpoint_cb=_noop)
    token = turn_gathered.set(record)
    try:
        with session_owner(SessionOwner(conversation_id=conv.id)):
            with pytest.raises(TurnPausedError) as paused:
                await drive(
                    world, db, {"file": TOKEN, "folder": "/f"}, tool="upload", attachment_refs=[ref]
                )
    finally:
        turn_gathered.reset(token)
    assert paused.value.kind == "tool_confirm"
    confirm = paused.value.confirm
    assert confirm.mcp_tool == "upload"
    # Both the recorded form (what the card and every row show) and the stored one
    # are the call as the model wrote it: the token, never the file.
    assert confirm.arguments == {"file": TOKEN, "folder": "/f"}
    assert confirm.raw_arguments == {"file": TOKEN, "folder": "/f"}
    assert "CARD-SECRET-BYTES" not in repr(confirm)
    assert _b64(b"CARD-SECRET-BYTES") not in repr(confirm)
    assert runner.calls.count("call") == 0  # nothing ran before the answer


@pytest.mark.asyncio
async def test_only_the_file_a_token_argument_names_goes_on_stdin(db, runner):
    """Two attachments on the turn, one token argument: the files map holds exactly
    the named one (an unnamed file's bytes never reach the service)."""
    world = await _world(db, runner)
    conv, _att, ref0 = await _conversation_with_file(db, world.user, b"named", "named.txt")
    message = await persist_user_message(db, conv, "another")
    (att2,) = await persist_message_attachments(
        db, message, [(b"UNNAMED-BYTES", "text/plain", "other.txt")], world.user.id
    )
    ref1 = AttachmentRef(
        index=1,
        media_type="text/plain",
        data=b"UNNAMED-BYTES",
        filename="other.txt",
        attachment_id=att2.id,
        data_available=True,
    )
    runner.call_handler = _echo_file
    with session_owner(SessionOwner(conversation_id=conv.id)):
        await drive(world, db, {"file": TOKEN}, tool="upload", attachment_refs=[ref0, ref1])
    (payload,) = runner.payloads()
    assert list(payload["files"]) == [TOKEN]
    assert _b64(b"UNNAMED-BYTES") not in json.dumps(payload)


@pytest.mark.asyncio
async def test_approving_the_card_runs_the_file_tool_and_the_service_gets_the_right_bytes(
    db, runner
):
    """The ask-before-running card, end to end at the chokepoint: the card (the paused call) holds
    the token; once the employee approves that exact call it runs, the argument is still the
    token and the file's bytes are on stdin."""
    world = await _world(db, runner, read_only=False)
    conv, _att, ref = await _conversation_with_file(db, world.user, b"APPROVED-BYTES")
    runner.call_handler = _echo_file
    record = TurnGathered(can_pause=True, checkpoint_cb=_noop)
    token = turn_gathered.set(record)
    arguments = {"file": TOKEN, "folder": "/f"}
    try:
        with session_owner(SessionOwner(conversation_id=conv.id)):
            with pytest.raises(TurnPausedError) as paused:
                await drive(world, db, arguments, tool="upload", attachment_refs=[ref])
            assert runner.calls.count("call") == 0
            confirm = paused.value.confirm
            assert confirm.arguments == arguments and "APPROVED-BYTES" not in repr(confirm)
            record.approved.add(confirm.approval_key)  # Approve
            result = await drive(world, db, arguments, tool="upload", attachment_refs=[ref])
    finally:
        turn_gathered.reset(token)
    assert result["read"] == len(b"APPROVED-BYTES") and result["arg"] == TOKEN
    (payload,) = runner.payloads()
    assert payload["args"] == arguments
    assert base64.b64decode(payload["files"][TOKEN]["data"]) == b"APPROVED-BYTES"
