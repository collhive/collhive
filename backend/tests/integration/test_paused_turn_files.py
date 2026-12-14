# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""Files delivered before a turn pauses, end to end.

The harness of ``test_tool_confirm``: the real ``_process_turn`` over
``FunctionModel``s, run by the real ``InProcessTurnRunner``; only the MCP
dispatch (which here also delivers files into the turn's collector, as an
environment, ``download_file`` or a service's ``send_file`` does) and the model
resolution are patched. Covered: a file delivered before the Approve card is on
the reply after Approve (the ``response`` frame, the stored message, a reload)
and is downloadable by its owner only; two pauses give every file once, in
delivery order, together with one delivered after the resume; Stop and expiry
of the paused turn keep the files with the stopped / expired reply; a pause that
cannot be stored stores them from memory with the error reply, leaving nothing
pending; a file that is never adopted is reaped by the pending reaper, and is
never an upload an employee can attach.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update

from backend.api.chat_pauses import stop_paused_turn, stop_paused_turn_for_new_prompt
from backend.constants import (
    PENDING_DELIVERED_FILE_TTL_SECONDS,
    PENDING_UPLOAD_TTL_SECONDS,
    TOOL_CONFIRM_EXPIRY_SECONDS,
)
from backend.db.models.conversations import Message, MessageAttachment
from backend.environments.context import DeliveredFile, turn_output_collector
from backend.services.attachment_uploads import (
    _pending_count,
    bind_pending_uploads,
    delete_pending_upload,
    reap_expired_pending_uploads,
)
from backend.services.environment_files import adopt_pending_delivered_files
from backend.services.errors import NotFoundError, ValidationError
from backend.tests.fixtures.chat_queue import queue_runner
from backend.tests.integration.test_attachment_download import _client
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    _truncate_after,  # noqa: F401 - autouse fixture
    finish,
    prompt_row,
    runner,
    session_factory,
    stored_state,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _fetch_messages,
    _get_conversation_detail,
    _make_user,
)
from backend.tests.integration.test_paused_turns import actor_of, start
from backend.tests.integration.test_tool_confirm import (
    TRANSFER,
    Dispatches,
    Planner,
    _restore_default,  # noqa: F401 - autouse fixture
    answer,
    asked,
    patched,
    reply,
    resumed_with,
    world,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

SUMMARY = DeliveredFile("summary.csv", "text/csv", b"a,b\n1,2\n")
RECEIPT = DeliveredFile("receipt.csv", "text/csv", b"id\n9\n")
AUDIT = DeliveredFile("audit.csv", "text/csv", b"x\n")


class Delivering(Dispatches):
    """A dispatch that delivers a file with the result of the tools in
    *delivers*, into the turn's collector - what an environment's /work/out,
    ``download_file`` and a service's ``send_file`` all do."""

    def __init__(self, delivers: dict[str, DeliveredFile]) -> None:
        super().__init__()
        self.delivers = delivers

    async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
        collector = turn_output_collector.get()
        assert collector is not None
        if tool_name in self.delivers:
            collector.files.append(self.delivers[tool_name])
        return await super().call_tool(base_url, server_name, tool_name, arguments, **kwargs)


PLAN = [("get_balance", {}), ("transfer", TRANSFER)]
BEFORE = {"get_balance": SUMMARY}


async def attached(maker, conv_id) -> list[tuple[str, int | None, str]]:
    """``(filename, message sequence | None if pending, role)`` of every file
    row of the conversation, in ``created_at`` order."""
    async with maker() as s:
        rows = (
            await s.execute(
                select(MessageAttachment.filename, Message.sequence, Message.role)
                .outerjoin(Message, Message.id == MessageAttachment.message_id)
                .where(
                    (Message.conversation_id == conv_id)
                    | (MessageAttachment.conversation_id == conv_id)
                )
                .order_by(MessageAttachment.created_at)
            )
        ).all()
    return [(r.filename, r.sequence, r.role) for r in rows]


def names(rows) -> list[str]:
    return [r[0] for r in rows]


async def pending_rows(maker, conv_id) -> list[str]:
    async with maker() as s:
        return list(
            (
                await s.execute(
                    select(MessageAttachment.filename).where(
                        MessageAttachment.conversation_id == conv_id,
                        MessageAttachment.message_id.is_(None),
                    )
                )
            ).scalars()
        )


# --- one pause --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_file_delivered_before_the_approve_card_is_on_the_reply(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)

    # At the pause: stored (pending, encrypted), the checkpoint names it by id only.
    assert await pending_rows(session_factory, conv.id) == ["summary.csv"]
    prompt = await prompt_row(session_factory, conv.id)
    state = await stored_state(session_factory, w.user.id, prompt.turn_checkpoint)
    assert len(state.delivered_files) == 1
    assert b"a,b" not in bytes(prompt.turn_checkpoint)
    async with session_factory() as s:
        blob = (
            await s.execute(
                select(MessageAttachment).where(MessageAttachment.id == state.delivered_files[0])
            )
        ).scalar_one()
    assert blob.user_id == w.user.id and blob.origin == "sandbox_output"
    assert blob.byte_size == len(SUMMARY.data)

    resumed = await resumed_with(
        runner, w.user, reply(card["request_id"], True), planner, dispatches
    )
    [response] = resumed.of_type("response")
    assert [f["filename"] for f in response["files"]] == ["summary.csv"]
    assert response["files"][0]["id"] == str(state.delivered_files[0])
    # Stored on the reply, once; nothing left pending.
    assert await attached(session_factory, conv.id) == [("summary.csv", 2, "assistant")]
    assert await pending_rows(session_factory, conv.id) == []
    # The replayed result was not dispatched again, so nothing was delivered twice.
    assert dispatches.calls == [("get_balance", {}), ("transfer", TRANSFER)]

    # A reload shows it, and only its owner downloads it.
    detail = await _get_conversation_detail(w.user, conv.id)
    reply_msg = [m for m in detail.messages if m.role == "assistant"][-1]
    assert [f.filename for f in reply_msg.files] == ["summary.csv"]
    async with _client(w.user) as client:
        ok = await client.get(
            f"/api/conversations/{conv.id}/attachments/{state.delivered_files[0]}"
        )
    assert ok.status_code == 200 and ok.content == SUMMARY.data
    other = await _make_user(session_factory)
    async with _client(other) as client:
        denied = await client.get(
            f"/api/conversations/{conv.id}/attachments/{state.delivered_files[0]}"
        )
    assert denied.status_code == 404


@pytest.mark.asyncio
async def test_no_delivered_file_means_no_pending_row_and_no_checkpoint_entry(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner([("transfer", TRANSFER)]), Delivering({})
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    prompt = await prompt_row(session_factory, conv.id)
    state = await stored_state(session_factory, w.user.id, prompt.turn_checkpoint)
    assert state.delivered_files == ()
    resumed = await resumed_with(
        runner, w.user, reply(card["request_id"], True), planner, dispatches
    )
    assert resumed.of_type("response")[0].get("files", []) == []
    assert await attached(session_factory, conv.id) == []


# --- several pauses, and files delivered after the resume -----------------------------------


@pytest.mark.asyncio
async def test_two_pauses_give_every_file_once_in_delivery_order(session_factory, runner):
    w, conv = await world(session_factory)
    plan = [("get_balance", {}), ("transfer", TRANSFER), ("wipe", {})]
    delivers = {"get_balance": SUMMARY, "transfer": RECEIPT, "wipe": AUDIT}
    viewer, planner, dispatches = Viewer(), Planner(plan), Delivering(delivers)
    first = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    assert await pending_rows(session_factory, conv.id) == ["summary.csv"]

    # Approve the transfer: it delivers a file, then the wipe asks (a second pause).
    second_viewer = Viewer()
    p1, p2 = patched(planner, dispatches)
    with p1, p2:
        assert await answer(runner, w.user, reply(first["request_id"], True), second_viewer)
        await until(lambda: second_viewer.of_type("tool_confirm_prompt") != [])
        await finish(runner)
    second = second_viewer.of_type("tool_confirm_prompt")[-1]
    assert sorted(await pending_rows(session_factory, conv.id)) == ["receipt.csv", "summary.csv"]
    prompt = await prompt_row(session_factory, conv.id)
    state = await stored_state(session_factory, w.user.id, prompt.turn_checkpoint)
    assert len(state.delivered_files) == 2

    resumed = await resumed_with(
        runner, w.user, reply(second["request_id"], True), planner, dispatches
    )
    [response] = resumed.of_type("response")
    assert [f["filename"] for f in response["files"]] == ["summary.csv", "receipt.csv", "audit.csv"]
    stored = await attached(session_factory, conv.id)
    assert stored == [
        ("summary.csv", 2, "assistant"),
        ("receipt.csv", 2, "assistant"),
        ("audit.csv", 2, "assistant"),
    ]
    detail = await _get_conversation_detail(w.user, conv.id)
    reply_msg = [m for m in detail.messages if m.role == "assistant"][-1]
    assert [f.filename for f in reply_msg.files] == ["summary.csv", "receipt.csv", "audit.csv"]


@pytest.mark.asyncio
async def test_the_carried_files_count_against_the_turns_file_limit(
    session_factory, runner, monkeypatch
):
    monkeypatch.setattr("backend.environments.context.ENVIRONMENT_OUTPUT_MAX_FILES", 2)
    w, conv = await world(session_factory)
    delivers = {"get_balance": SUMMARY, "transfer": RECEIPT}
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(delivers)
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    seen: list[int] = []

    class Probe(Delivering):
        async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
            seen.append(turn_output_collector.get().files_left())
            return await super().call_tool(base_url, server_name, tool_name, arguments, **kwargs)

    probe = Probe(delivers)
    p1, p2 = patched(planner, probe)
    with p1, p2:
        assert await answer(runner, w.user, reply(card["request_id"], True), Viewer())
        await until(lambda: seen != [])
        await finish(runner)
    # One slot of two was taken by the file the first attempt delivered.
    assert seen == [1]


# --- Stop and expiry of the paused turn -----------------------------------------------------


@pytest.mark.asyncio
async def test_stop_of_the_paused_turn_keeps_the_file_with_the_stopped_reply(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    assert await pending_rows(session_factory, conv.id) == ["summary.csv"]

    frames = await stop_paused_turn(runner, actor_of(w.user), conv.id)
    await finish(runner)
    assert frames and frames[0]["code"] == "stopped"
    assert await attached(session_factory, conv.id) == [("summary.csv", 2, "assistant")]
    assert await pending_rows(session_factory, conv.id) == []
    _prompt, stopped = await _fetch_messages(session_factory, conv.id)
    # The Continue checkpoint does not name the file again: adopted once, here.
    state = await stored_state(session_factory, w.user.id, stopped.resume_state)
    assert state.delivered_files == ()
    detail = await _get_conversation_detail(w.user, conv.id)
    assert [f.filename for m in detail.messages if m.role == "assistant" for f in m.files] == [
        "summary.csv"
    ]


@pytest.mark.asyncio
async def test_expiry_of_the_paused_turn_keeps_the_file_with_the_reply(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    paused_at = (await prompt_row(session_factory, conv.id)).turn_paused_at

    later = paused_at + timedelta(seconds=TOOL_CONFIRM_EXPIRY_SECONDS + 60)
    p1, p2 = patched(planner, dispatches)
    with p1, p2:
        sweeper = queue_runner(runner)
        assert await sweeper.sweep_expired_tool_confirms(later) == 1
        await sweeper.claim_available()
        await until(lambda: planner.returns != [])
        await finish(runner)
    assert await attached(session_factory, conv.id) == [("summary.csv", 2, "assistant")]
    assert await pending_rows(session_factory, conv.id) == []


# --- a pause that cannot be stored; discarded and stray files -------------------------------


@pytest.mark.asyncio
async def test_a_pause_that_cannot_be_stored_stores_the_file_with_the_error_reply(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    p1, p2 = patched(planner, dispatches)
    with p1, p2, patch("backend.api.chat.pause_turn_attempt", AsyncMock(return_value=False)):
        start(runner, session_factory, w.user, conv.id, viewer)
        await until(lambda: viewer.of_type("error") != [])
        await finish(runner)
    # In memory still, so stored once with the error reply; the pending copy is gone.
    assert await attached(session_factory, conv.id) == [("summary.csv", 2, "assistant")]
    assert await pending_rows(session_factory, conv.id) == []


@pytest.mark.asyncio
async def test_a_delivered_file_is_never_an_upload_the_employee_can_attach(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    async with session_factory() as s:
        row = (
            await s.execute(
                select(MessageAttachment).where(MessageAttachment.conversation_id == conv.id)
            )
        ).scalar_one()
    prompt = await prompt_row(session_factory, conv.id)
    with pytest.raises(ValidationError):
        await bind_pending_uploads(
            user_id=w.user.id,
            conversation_id=conv.id,
            message_id=prompt.id,
            attachment_ids=[row.id],
        )
    await finish(runner)


async def _reap_at(delta_seconds: int) -> int:
    return await reap_expired_pending_uploads(
        now=datetime.now(UTC) + timedelta(seconds=delta_seconds)
    )


@pytest.mark.asyncio
async def test_the_reaper_never_deletes_a_file_a_still_paused_turn_names(session_factory, runner):
    """Desktop and soft-limit pauses never expire, so the turn may be answered
    after any number of days: the reaper keys on the live turn, not the kind."""
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    late = PENDING_DELIVERED_FILE_TTL_SECONDS + 3600  # 73 h
    assert await _reap_at(late) == 0
    assert await pending_rows(session_factory, conv.id) == ["summary.csv"]

    resumed = await resumed_with(
        runner, w.user, reply(card["request_id"], True), planner, dispatches
    )
    assert [f["filename"] for f in resumed.of_type("response")[0]["files"]] == ["summary.csv"]
    assert await attached(session_factory, conv.id) == [("summary.csv", 2, "assistant")]


@pytest.mark.asyncio
async def test_a_file_nothing_can_adopt_any_more_is_reaped_after_its_ttl(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    # The turn is discarded without adopting (a new prompt or a Retry cleared it).
    async with session_factory() as s:
        await s.execute(
            update(Message)
            .where(Message.conversation_id == conv.id, Message.role == "user")
            .values(turn_status="ended", turn_checkpoint=None)
        )
        await s.commit()
    assert PENDING_UPLOAD_TTL_SECONDS < PENDING_DELIVERED_FILE_TTL_SECONDS
    # Older than an upload's day, younger than its own TTL: kept.
    assert await _reap_at(PENDING_UPLOAD_TTL_SECONDS + 60) == 0
    assert await pending_rows(session_factory, conv.id) == ["summary.csv"]
    assert await _reap_at(PENDING_DELIVERED_FILE_TTL_SECONDS + 60) == 1
    assert await pending_rows(session_factory, conv.id) == []
    await finish(runner)


# --- a file the carry cannot read, uploads' limits, ownership, bounds -------------------------


@pytest.mark.asyncio
async def test_a_failed_read_of_the_carried_files_still_adopts_them(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    with patch(
        "backend.api.chat.load_pending_delivered_files", AsyncMock(side_effect=RuntimeError("db"))
    ):
        resumed = await resumed_with(
            runner, w.user, reply(card["request_id"], True), planner, dispatches
        )
    assert [f["filename"] for f in resumed.of_type("response")[0]["files"]] == ["summary.csv"]
    assert await attached(session_factory, conv.id) == [("summary.csv", 2, "assistant")]


@pytest.mark.asyncio
async def test_delivered_pending_files_are_not_uploads(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    async with session_factory() as s:
        row_id = (
            await s.execute(
                select(MessageAttachment.id).where(MessageAttachment.conversation_id == conv.id)
            )
        ).scalar_one()
        # They do not count against the 20 pending uploads a user may hold.
        assert await _pending_count(s, w.user.id) == 0
    # The employee's DELETE of a pending upload does not reach one.
    with pytest.raises(NotFoundError):
        await delete_pending_upload(w.user.id, row_id)
    assert await pending_rows(session_factory, conv.id) == ["summary.csv"]
    await finish(runner)


@pytest.mark.asyncio
async def test_a_pending_file_is_adopted_only_for_its_own_user(session_factory, runner):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    async with session_factory() as s:
        row_id = (
            await s.execute(
                select(MessageAttachment.id).where(MessageAttachment.conversation_id == conv.id)
            )
        ).scalar_one()
    prompt = await prompt_row(session_factory, conv.id)
    other = await _make_user(session_factory)
    assert (
        await adopt_pending_delivered_files(
            message_id=prompt.id,
            user_id=other.id,
            conversation_id=conv.id,
            attachment_ids=[row_id],
        )
        == []
    )
    assert await pending_rows(session_factory, conv.id) == ["summary.csv"]
    await finish(runner)


@pytest.mark.asyncio
async def test_the_carried_files_count_against_the_turns_byte_limit(
    session_factory, runner, monkeypatch
):
    monkeypatch.setattr(
        "backend.environments.context.ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES", len(SUMMARY.data) + 5
    )
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    seen: list[int] = []

    class Probe(Delivering):
        async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
            seen.append(turn_output_collector.get().bytes_left())
            return await super().call_tool(base_url, server_name, tool_name, arguments, **kwargs)

    p1, p2 = patched(planner, Probe(BEFORE))
    with p1, p2:
        assert await answer(runner, w.user, reply(card["request_id"], True), Viewer())
        await until(lambda: seen != [])
        await finish(runner)
    assert seen == [5]


# --- a resumed attempt that fails; a new prompt over the paused turn --------------------------


@pytest.mark.asyncio
async def test_a_resumed_attempt_that_fails_adopts_the_files_onto_the_error_reply(
    session_factory, runner
):
    from backend.mcp_client.client import McpCallError

    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    card = await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)

    class Failing(Delivering):
        async def call_tool(self, base_url, server_name, tool_name, arguments, **kwargs):
            raise McpCallError("boom")

    resumed = await resumed_with(
        runner, w.user, reply(card["request_id"], True), planner, Failing(BEFORE), want="error"
    )
    assert resumed.of_type("response") == []
    assert await attached(session_factory, conv.id) == [("summary.csv", 2, "assistant")]
    assert await pending_rows(session_factory, conv.id) == []
    _prompt, error_reply = await _fetch_messages(session_factory, conv.id)
    if error_reply.resume_state is not None:
        state = await stored_state(session_factory, w.user.id, error_reply.resume_state)
        # A Continue must not adopt them a second time.
        assert state.delivered_files == ()


@pytest.mark.asyncio
async def test_a_new_prompt_over_a_paused_turn_keeps_the_file_with_the_stopped_reply(
    session_factory, runner
):
    w, conv = await world(session_factory)
    viewer, planner, dispatches = Viewer(), Planner(PLAN), Delivering(BEFORE)
    await asked(runner, session_factory, w.user, conv, viewer, planner, dispatches)
    frames = await stop_paused_turn_for_new_prompt(
        runner, actor_of(w.user), {"conversation_id": str(conv.id), "message": "new"}
    )
    await finish(runner)
    assert frames and frames[0]["code"] == "stopped"
    assert await attached(session_factory, conv.id) == [("summary.csv", 2, "assistant")]
    assert await pending_rows(session_factory, conv.id) == []
