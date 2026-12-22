# ruff: noqa: F811, F401
"""The Admin Assistant's WebSocket turn with files and secret values.

Drives ``_handle_admin_agent`` with the transport suite's ``FakeWebSocket`` and a mocked
``AdminAgent`` (the tool loop itself is covered elsewhere), against a real database: what the
model is told about an attached file, the file frames for what tools produced, and - the point of
the secret redaction - that a value typed into a tool call is in none of the frames and none of
the stored rows once the turn is over."""

from __future__ import annotations

import json

import pytest

from backend.admin_agent.agent import AdminAgentResponse
from backend.admin_agent.tools.wrapper import turn_secret_values
from backend.db.constants import TraceEventType
from backend.services import admin_chat, admin_chat_files
from backend.telemetry.writer import _trace_stream_cb
from backend.tests.integration.test_admin_agent_ws import (
    FakeWebSocket,
    _make_bearer_token,
    _make_user,
    _mock_admin_agent,
    _run_and_capture,
    engine,
    isolated_env,
    session_factory,
)

SECRET = "sk-live-correct-horse-battery-9876"
CSV = b"id,total\n1,41\n"


@pytest.mark.asyncio
async def test_a_secret_typed_into_a_tool_call_is_scrubbed_from_everything_the_turn_sends_or_stores(
    session_factory,
):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)
    prompt = f"Set the API_KEY secret of the Files service to {SECRET}"

    async def _fake_run(**kwargs):
        # What the wrapper does when the model calls a tool with a secret argument.
        turn_secret_values.get().append(SECRET)
        cb = _trace_stream_cb.get(None)
        assert cb is not None
        # DEBUG payloads quote the prompt and the model's tool call.
        await cb(
            TraceEventType.LLM_REQUEST_PAYLOAD, 0, "admin_agent", {"message": kwargs["prompt"]}
        )
        await cb(
            TraceEventType.LLM_RESPONSE_PAYLOAD,
            1,
            "admin_agent",
            {"messages": [{"kind": "tool_call", "args": {"value": SECRET}}]},
        )
        return AdminAgentResponse(text=f"Done. (I stored {SECRET}.)")

    patcher, _ = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": prompt, "detailed": True}])
    with patcher:
        await _run_and_capture(ws, token)

    sent = json.dumps(ws.sent)
    assert SECRET not in sent, "no frame carries the value"
    assert "[secret removed]" in sent
    assert len(ws.frames_of_type("trace_event")) == 2, "the trace is still there, scrubbed"
    conversation = await admin_chat.get_conversation_with_messages(admin.id)
    stored = json.dumps([m.model_dump(mode="json") for m in conversation.messages])
    assert SECRET not in stored, "neither the stored prompt, answer nor stored trace holds it"
    user_turn = next(m for m in conversation.messages if m.role == "user")
    assert user_turn.content == "Set the API_KEY secret of the Files service to [secret removed]"
    history = await admin_chat.load_history_for_llm(admin.id)
    assert SECRET not in json.dumps(list(history)), "a later turn's history does not carry it"


@pytest.mark.asyncio
async def test_a_turn_without_a_secret_stores_the_prompt_as_typed(session_factory):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def _fake_run(**kwargs):
        assert turn_secret_values.get() == []
        return AdminAgentResponse(text="ok")

    patcher, _ = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "list my services"}])
    with patcher:
        await _run_and_capture(ws, token)
    conversation = await admin_chat.get_conversation_with_messages(admin.id)
    assert [m.content for m in conversation.messages] == ["list my services", "ok"]


@pytest.mark.asyncio
async def test_an_attached_file_reaches_the_model_as_a_token_and_the_history_keeps_it(
    session_factory,
):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)
    file = await admin_chat_files.store_upload(admin.id, "totals.csv", CSV, "text/csv")
    seen: dict[str, str] = {}

    async def _fake_run(**kwargs):
        seen["prompt"] = kwargs["prompt"]
        return AdminAgentResponse(text="Looked.")

    patcher, _ = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(
        frames=[{"type": "prompt", "prompt": "import this", "file_ids": [str(file.id)]}]
    )
    with patcher:
        await _run_and_capture(ws, token)

    assert seen["prompt"].startswith("import this")
    assert "<attachment:1> totals.csv (text/csv, 14 B)" in seen["prompt"]
    assert CSV.decode() not in seen["prompt"], "the bytes never reach the model"
    conversation = await admin_chat.get_conversation_with_messages(admin.id)
    user_turn = next(m for m in conversation.messages if m.role == "user")
    assert user_turn.content == "import this", "the stored prompt is what the admin typed"
    assert [f.token for f in user_turn.files] == ["<attachment:1>"]
    history = await admin_chat.load_history_for_llm(admin.id)
    assert "<attachment:1> totals.csv" in next(m for m in history if m["role"] == "user")["content"]


@pytest.mark.asyncio
async def test_a_file_that_is_not_the_admins_own_is_refused_before_the_prompt_is_stored(
    session_factory,
):
    admin = await _make_user(session_factory, is_admin=True)
    other = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)
    theirs = await admin_chat_files.store_upload(other.id, "theirs.csv", CSV)

    patcher, agent = _mock_admin_agent(lambda **kw: AdminAgentResponse(text="x"))
    ws = FakeWebSocket(
        frames=[{"type": "prompt", "prompt": "use it", "file_ids": [str(theirs.id)]}]
    )
    with patcher:
        await _run_and_capture(ws, token)
    (error,) = ws.frames_of_type("error")
    assert "attach it again" in error["detail"].lower()
    agent.run.assert_not_awaited()
    assert (await admin_chat.get_conversation_with_messages(admin.id)).messages == []

    bad = FakeWebSocket(frames=[{"type": "prompt", "prompt": "use it", "file_ids": ["nope"]}])
    with patcher:
        await _run_and_capture(bad, token)
    assert bad.frames_of_type("error")[0]["detail"] == "file_ids must be file ids"


@pytest.mark.asyncio
async def test_files_a_tool_produced_are_sent_as_frames_and_belong_to_the_stored_answer(
    session_factory,
):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def _fake_run(**kwargs):
        await admin_chat_files.store_download(
            admin.id, "shares-1.0.0.zip", b"PK-zip-bytes", "application/zip"
        )
        return AdminAgentResponse(text="Exported.")

    patcher, _ = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "export it"}])
    with patcher:
        await _run_and_capture(ws, token)

    types = [f["type"] for f in ws.sent]
    assert types == ["text", "file", "done"], "the chip arrives with the answer, before done"
    frame = ws.frames_of_type("file")[0]
    assert (frame["name"], frame["content_type"], frame["direction"]) == (
        "shares-1.0.0.zip",
        "application/zip",
        "download",
    )
    assert frame["token"] == "<attachment:1>" and "PK-zip-bytes" not in json.dumps(ws.sent)
    conversation = await admin_chat.get_conversation_with_messages(admin.id)
    answer = next(m for m in conversation.messages if m.role == "assistant")
    assert [(f.name, f.direction) for f in answer.files] == [("shares-1.0.0.zip", "download")]
    assert await admin_chat_files.pending_downloads(admin.id) == [], "linked to the answer"
    _file, data = await admin_chat_files.content(admin.id, answer.files[0].id)
    assert data == b"PK-zip-bytes"


@pytest.mark.asyncio
async def test_a_turn_that_fails_after_a_secret_was_typed_still_scrubs_the_stored_prompt(
    session_factory,
):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def _fake_run(**kwargs):
        turn_secret_values.get().append(SECRET)
        raise RuntimeError("the model fell over")

    patcher, _ = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": f"store {SECRET} as API_KEY"}])
    with patcher:
        await _run_and_capture(ws, token)
    assert ws.frames_of_type("error")
    conversation = await admin_chat.get_conversation_with_messages(admin.id)
    assert SECRET not in json.dumps([m.model_dump(mode="json") for m in conversation.messages])
    assert [m.content for m in conversation.messages] == ["store [secret removed] as API_KEY"]


@pytest.mark.asyncio
async def test_a_secret_typed_in_one_turn_and_stored_in_a_later_one_leaves_the_whole_history(
    session_factory,
):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def first(**kwargs):
        cb = _trace_stream_cb.get(None)
        await cb(
            TraceEventType.LLM_REQUEST_PAYLOAD, 0, "admin_agent", {"message": kwargs["prompt"]}
        )
        return AdminAgentResponse(text=f"Noted: {SECRET}")

    async def second(**kwargs):
        assert SECRET in json.dumps(kwargs["message_history"]), "the model reads it from history"
        turn_secret_values.get().append(SECRET)
        return AdminAgentResponse(text="Stored.")

    patcher, _ = _mock_admin_agent(first)
    ws1 = FakeWebSocket(
        frames=[{"type": "prompt", "prompt": f"The key is {SECRET}", "detailed": True}]
    )
    with patcher:
        await _run_and_capture(ws1, token)
    conversation = await admin_chat.get_conversation_with_messages(admin.id)
    assert SECRET in json.dumps([m.model_dump(mode="json") for m in conversation.messages])

    patcher, _ = _mock_admin_agent(second)
    ws2 = FakeWebSocket(frames=[{"type": "prompt", "prompt": "Store it as API_KEY"}])
    with patcher:
        await _run_and_capture(ws2, token)
    conversation = await admin_chat.get_conversation_with_messages(admin.id)
    assert SECRET not in json.dumps([m.model_dump(mode="json") for m in conversation.messages])
    history = await admin_chat.load_history_for_llm(admin.id)
    assert SECRET not in json.dumps(list(history))


@pytest.mark.asyncio
async def test_downloads_of_a_failed_turn_are_sent_before_the_error_and_stay_with_that_turn(
    session_factory,
):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def failing(**kwargs):
        await admin_chat_files.store_download(admin.id, "half.zip", b"PK", "application/zip")
        raise RuntimeError("the model fell over")

    patcher, _ = _mock_admin_agent(failing)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "export it"}])
    with patcher:
        await _run_and_capture(ws, token)
    assert [f["type"] for f in ws.sent] == ["file", "error"]
    conversation = await admin_chat.get_conversation_with_messages(admin.id)
    (prompt,) = [m for m in conversation.messages if m.role == "user"]
    assert [f.name for f in prompt.files] == ["half.zip"], "kept with the turn's own prompt"

    async def fine(**kwargs):
        return AdminAgentResponse(text="Unrelated.")

    patcher, _ = _mock_admin_agent(fine)
    ws2 = FakeWebSocket(frames=[{"type": "prompt", "prompt": "something else"}])
    with patcher:
        await _run_and_capture(ws2, token)
    assert ws2.frames_of_type("file") == []
    answer = [
        m
        for m in (await admin_chat.get_conversation_with_messages(admin.id)).messages
        if m.role == "assistant"
    ]
    assert all(m.files == [] for m in answer), "never attached to another turn's answer"


@pytest.mark.asyncio
async def test_two_turns_of_one_admin_never_take_each_others_pending_downloads(session_factory):
    from uuid import uuid4

    admin = await _make_user(session_factory, is_admin=True)
    turn_a, turn_b = uuid4(), uuid4()
    for turn, name in ((turn_a, "a.zip"), (turn_b, "b.zip")):
        token = admin_chat_files.current_turn.set(turn)
        await admin_chat_files.store_download(admin.id, name, b"x")
        admin_chat_files.current_turn.reset(token)
    assert [f.name for f in await admin_chat_files.pending_downloads(admin.id, turn_a)] == ["a.zip"]
    message_id = await admin_chat.persist_user_message(admin.id, "hi")
    linked = await admin_chat_files.link_pending_downloads(admin.id, turn_b, message_id)
    assert [f.name for f in linked] == ["b.zip"]
    assert [f.name for f in await admin_chat_files.pending_downloads(admin.id, turn_a)] == ["a.zip"]


@pytest.mark.asyncio
async def test_the_debug_payloads_are_sent_live_but_never_stored_with_the_answer(session_factory):
    """Both payloads reach the client as frames; the stored answer keeps the other trace rows."""
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def _fake_run(**kwargs):
        cb = _trace_stream_cb.get(None)
        assert cb is not None
        await cb(
            TraceEventType.LLM_REQUEST_PAYLOAD,
            0,
            "admin_agent",
            {"system_prompt": "SYSPROMPT-LIVE-ONLY", "history": [], "message": "hi"},
        )
        await cb(
            TraceEventType.LLM_RESPONSE_PAYLOAD,
            1,
            "admin_agent",
            {"response": "RESPONSE-LIVE-ONLY"},
        )
        await cb(TraceEventType.TOOL_SELECTED, 2, "admin_agent", {"tool": "list_things"})
        return AdminAgentResponse(text="ok")

    patcher, _ = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "hi", "debug": True, "detailed": True}])
    with patcher:
        await _run_and_capture(ws, token)

    live = {f["event_type"] for f in ws.frames_of_type("trace_event")}
    assert {"llm_request_payload", "llm_response_payload"} <= live
    conversation = await admin_chat.get_conversation_with_messages(admin.id)
    stored = [m.model_dump(mode="json") for m in conversation.messages]
    text = json.dumps(stored)
    assert "SYSPROMPT-LIVE-ONLY" not in text and "RESPONSE-LIVE-ONLY" not in text
    kept = [e["event_type"] for m in stored for e in (m.get("trace_events") or [])]
    assert "llm_request_payload" not in kept and "llm_response_payload" not in kept
    assert "tool_selected" in kept
