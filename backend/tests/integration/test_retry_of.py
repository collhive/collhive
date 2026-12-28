"""`retry_of` — re-running a stored prompt.

A chat frame carrying `retry_of: <user message id>` stores no new user
message: `_process_turn` reads the stored message's text and its stored
attachments back and runs that prompt once, with a history that stops
before it (so neither the prompt twice nor a failed attempt's error reply
reaches the model). The new answer is stored as an assistant reply; a
failed attempt's error reply stays as the record. A `retry_of` that is not
this user's latest user message in this conversation is refused
(`retry_not_allowed`) and nothing is stored.

Also the `error` frame's retry metadata: `retryable` per code class,
`wrote_tools` from the turn's record of dispatched writes, and
`user_message_id` on `error` / `needs_consent` / `needs_credential`.

Drives the real `_process_turn` on committed sessions with only
`Supervisor` patched (same harness as test_failed_turn_persistence.py).
"""

import base64
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.exceptions import ProfileDeniedError
from backend.agents.groups.base import turn_dispatched_writes
from backend.agents.llm import LLMTransientError
from backend.agents.supervisor import (
    RBACDeniedError,
    RouteSelectionError,
    SkillNotInvocableError,
    SupervisorResult,
)
from backend.constants import RETRY_NOT_ALLOWED_DETAIL
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer
from backend.db.models.conversations import Conversation, Message, MessageAttachment
from backend.db.models.tenant import TenantConfig
from backend.identity.tokens import OAuthTransientError
from backend.mcp_client.client import McpCallError
from backend.oauth.consent import OAuthConsentRequired
from backend.services._conversations_crypto import decrypt_message_content
from backend.services.attachment_uploads import store_pending_upload
from backend.services.mcp_credentials import CredentialRequired
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket,
    _drain_background_tasks,
    _fetch_messages,
    _get_conversation_detail,
    _make_conversation,
    _make_user,
    _patched_supervisor,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    """A fresh-engine async_sessionmaker over committed sessions."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# A tiny PNG-typed payload — the attachment validator checks the media
# type and size only, never the bytes.
PNG = b"\x89PNG\r\n\x1a\n" + b"retry-of-test-image"
PROMPT = "import this statement please"


class _Recorder:
    """A Supervisor.run stand-in: records each call's kwargs, then plays the
    next scripted outcome (an exception to raise, or a SupervisorResult)."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if callable(outcome) and not isinstance(outcome, SupervisorResult):
            outcome = outcome(**kwargs)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


async def _turn(maker, user, frame: dict, run_impl) -> FakeWebSocket:
    from backend.api import chat as chat_module

    async def _impl(**kwargs):
        result = run_impl(**kwargs)
        return await result if hasattr(result, "__await__") else result

    ws = FakeWebSocket()
    async with maker() as db:
        with _patched_supervisor(_impl):
            await chat_module._process_turn(ws, user, db, frame)
    await _drain_background_tasks()
    return ws


async def _plain(maker, user_id, messages: list[Message]) -> list[tuple[str, str]]:
    async with maker() as s:
        return [(m.role, await decrypt_message_content(s, m.content, user_id)) for m in messages]


async def _attachment_count(maker, conversation_id) -> int:
    async with maker() as s:
        return (
            await s.execute(
                select(func.count())
                .select_from(MessageAttachment)
                .join(Message, Message.id == MessageAttachment.message_id)
                .where(Message.conversation_id == conversation_id)
            )
        ).scalar_one()


def _frame(conversation_id, *, message=PROMPT, retry_of=None, attachment_ids=None) -> dict:
    frame: dict = {"message": message, "conversation_id": str(conversation_id)}
    if retry_of is not None:
        frame["retry_of"] = str(retry_of)
    if attachment_ids is not None:
        frame["attachment_ids"] = attachment_ids
    return frame


async def _uploaded(user, conversation_id, files: list[dict]) -> list[str]:
    """Store *files* as pending uploads (what the upload route does) and
    return their ids, ready for a frame's `attachment_ids`."""
    return [
        str(
            (
                await store_pending_upload(
                    user_id=user.id,
                    conversation_id=conversation_id,
                    media_type=f["media_type"],
                    filename=f.get("filename"),
                    data=base64.b64decode(f["data"]),
                )
            ).attachment_id
        )
        for f in files
    ]


def _png_attachment() -> list[dict]:
    return [
        {
            "media_type": "image/png",
            "data": base64.b64encode(PNG).decode(),
            "filename": "statement.png",
        }
    ]


async def _oauth_server(maker) -> McpServer:
    """A real OAuth server so `begin_consent` succeeds (needs a public_url)."""
    async with maker() as s:
        server = McpServer(
            display_name=f"Depot {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            enabled=True,
            auth_type="oauth",
            oauth_client_id="client-123",
            oauth_authorize_url="https://idp.example.com/authorize",
            oauth_scopes=["read"],
        )
        s.add(server)
        cfg = (await s.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            s.add(
                TenantConfig(
                    tenant_name="Test Tenant",
                    app_display_name="Test App",
                    public_url="https://collhive.example.com",
                )
            )
        else:
            cfg.public_url = "https://collhive.example.com"
        await s.commit()
        await s.refresh(server)
        return server


def _assert_reused_the_attachment(call: dict) -> None:
    """The retry turn's model input carries the stored attachment — the
    answering call's bytes and the tool loop's `<attachment:0>` reference."""
    attachments = call["attachments"]
    assert attachments is not None and [a.data for a in attachments] == [PNG]
    assert [a.media_type for a in attachments] == ["image/png"]
    refs = call["attachment_refs"]
    assert [(r.index, r.data, r.filename) for r in refs] == [(0, PNG, "statement.png")]


# ===========================================================================
# The resend: after consent, after a credential
# ===========================================================================


@pytest.mark.asyncio
async def test_retry_after_consent_reuses_the_message_and_its_attachment(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    server = await _oauth_server(session_factory)
    sup = _Recorder(
        OAuthConsentRequired(
            mcp_server_id=server.id, mcp_server_name=server.display_name, reason="initial"
        ),
        SupervisorResult(response="Imported 12 transactions."),
    )

    ws1 = await _turn(
        session_factory,
        user,
        _frame(conv.id, attachment_ids=await _uploaded(user, conv.id, _png_attachment())),
        sup,
    )
    (consent,) = ws1.frames_of_type("needs_consent")
    stored = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in stored] == ["user"]
    assert consent["user_message_id"] == str(stored[0].id)

    # The client's resend: the same text, no attachments, `retry_of`.
    ws2 = await _turn(
        session_factory, user, _frame(conv.id, retry_of=consent["user_message_id"]), sup
    )

    assert ws2.frames_of_type("error") == []
    assert ws2.frames_of_type("response")[0]["content"] == "Imported 12 transactions."
    msgs = await _fetch_messages(session_factory, conv.id)
    # The user message is stored ONCE, its attachment once.
    assert await _plain(session_factory, user.id, msgs) == [
        ("user", PROMPT),
        ("assistant", "Imported 12 transactions."),
    ]
    assert await _attachment_count(session_factory, conv.id) == 1
    retry_call = sup.calls[1]
    assert retry_call["message"] == PROMPT
    assert retry_call["message_history"] == []
    _assert_reused_the_attachment(retry_call)


@pytest.mark.asyncio
async def test_retry_after_a_credential_reuses_the_message_and_its_attachment(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    sup = _Recorder(
        CredentialRequired(uuid.uuid4(), "Depot", "bearer"),
        SupervisorResult(response="Imported."),
    )

    ws1 = await _turn(
        session_factory,
        user,
        _frame(conv.id, attachment_ids=await _uploaded(user, conv.id, _png_attachment())),
        sup,
    )
    (prompt,) = ws1.frames_of_type("needs_credential")
    stored = await _fetch_messages(session_factory, conv.id)
    assert prompt["user_message_id"] == str(stored[0].id)

    await _turn(session_factory, user, _frame(conv.id, retry_of=prompt["user_message_id"]), sup)

    msgs = await _fetch_messages(session_factory, conv.id)
    assert await _plain(session_factory, user.id, msgs) == [
        ("user", PROMPT),
        ("assistant", "Imported."),
    ]
    assert await _attachment_count(session_factory, conv.id) == 1
    _assert_reused_the_attachment(sup.calls[1])


# ===========================================================================
# A failed turn, then a retry
# ===========================================================================


@pytest.mark.asyncio
async def test_retry_after_a_failed_turn_keeps_the_error_and_builds_a_clean_history(
    session_factory,
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    sup = _Recorder(
        SupervisorResult(response="Earlier answer."),
        LLMTransientError("gpt-x", status_code=503, attempts=2),
        SupervisorResult(response="The new answer."),
    )

    await _turn(session_factory, user, _frame(conv.id, message="earlier question"), sup)
    ws_failed = await _turn(session_factory, user, _frame(conv.id), sup)
    (error,) = ws_failed.frames_of_type("error")
    assert error["code"] == "llm_transient"
    assert error["retryable"] is True
    assert error["wrote_tools"] == []

    ws_retry = await _turn(
        session_factory, user, _frame(conv.id, retry_of=error["user_message_id"]), sup
    )
    assert ws_retry.frames_of_type("response")[0]["content"] == "The new answer."

    msgs = await _fetch_messages(session_factory, conv.id)
    error_text = "The AI model is temporarily unavailable. Please try again in a moment."
    assert await _plain(session_factory, user.id, msgs) == [
        ("user", "earlier question"),
        ("assistant", "Earlier answer."),
        ("user", PROMPT),
        ("assistant", error_text),  # the failed attempt, kept as the record
        ("assistant", "The new answer."),
    ]
    assert str(msgs[2].id) == error["user_message_id"]

    # The model input is the prompt ONCE, with no error text in its history.
    retry_call = sup.calls[2]
    assert retry_call["message"] == PROMPT
    assert retry_call["message_history"] == [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "Earlier answer."},
    ]

    # After a reload: the prompt, the error reply (is_error), then the answer.
    detail = await _get_conversation_detail(user, conv.id)
    assert [(m.role, m.content, m.is_error) for m in detail.messages[2:]] == [
        ("user", PROMPT, False),
        ("assistant", error_text, True),
        ("assistant", "The new answer.", False),
    ]


# ===========================================================================
# Refusals — nothing stored
# ===========================================================================


@pytest.mark.asyncio
async def test_retry_of_is_refused_unless_it_is_this_users_latest_user_message(
    session_factory,
):
    user = await _make_user(session_factory)
    other = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    second_conv = await _make_conversation(session_factory, user.id)
    others_conv = await _make_conversation(session_factory, other.id)
    seed = _Recorder(
        SupervisorResult(response="a1"),
        SupervisorResult(response="a2"),
        SupervisorResult(response="b1"),
        SupervisorResult(response="o1"),
    )
    await _turn(session_factory, user, _frame(conv.id, message="first"), seed)
    await _turn(session_factory, user, _frame(conv.id, message="second"), seed)
    await _turn(session_factory, user, _frame(second_conv.id, message="elsewhere"), seed)
    await _turn(session_factory, other, _frame(others_conv.id, message="not yours"), seed)
    first, a1, second, a2 = await _fetch_messages(session_factory, conv.id)
    (elsewhere, _b1) = await _fetch_messages(session_factory, second_conv.id)
    (not_yours, _o1) = await _fetch_messages(session_factory, others_conv.id)

    refusals = {
        "another user's message": not_yours.id,
        "another conversation's message": elsewhere.id,
        "an older user message": first.id,
        "an assistant message": a2.id,
        "an unknown id": uuid.uuid4(),
    }
    for label, message_id in refusals.items():
        sup = _Recorder()  # any Supervisor call would fail the pop
        ws = await _turn(session_factory, user, _frame(conv.id, retry_of=message_id), sup)
        assert ws.frames_of_type("error") == [
            {
                "type": "error",
                "code": "retry_not_allowed",
                "detail": RETRY_NOT_ALLOWED_DETAIL,
                "retryable": False,
                "wrote_tools": [],
                "skills_changed": False,
                "workspace_daemons_restarted": False,
                "user_message_id": None,
            }
        ], label
        assert sup.calls == [], label

    # Another user's conversation is not found at all.
    sup = _Recorder()
    ws = await _turn(session_factory, user, _frame(others_conv.id, retry_of=not_yours.id), sup)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["not_found"]
    # No conversation at all: a retry needs one.
    ws = await _turn(session_factory, user, {"message": PROMPT, "retry_of": str(second.id)}, sup)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]
    assert sup.calls == []

    # Nothing was stored by any refused retry.
    assert [m.id for m in await _fetch_messages(session_factory, conv.id)] == [
        first.id,
        a1.id,
        second.id,
        a2.id,
    ]
    async with session_factory() as s:
        convs = (
            await s.execute(
                select(func.count())
                .select_from(Conversation)
                .where(Conversation.user_id == user.id)
            )
        ).scalar_one()
    assert convs == 2

    # The latest user message, once answered, is refused too (the answered
    # case has its own tests below).
    sup = _Recorder()
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=second.id), sup)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]
    assert sup.calls == []


@pytest.mark.asyncio
async def test_a_retry_after_a_successful_retry_is_refused(session_factory):
    """A prompt is retryable only while unanswered: once a retry has answered
    it, the same `retry_of` (a double-click, a stale client) is refused and
    re-runs nothing."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    sup = _Recorder(
        LLMTransientError("gpt-x", status_code=503, attempts=2),
        SupervisorResult(response="Invoice created."),
    )
    ws = await _turn(session_factory, user, _frame(conv.id), sup)
    (error,) = ws.frames_of_type("error")
    await _turn(session_factory, user, _frame(conv.id, retry_of=error["user_message_id"]), sup)
    before = [m.id for m in await _fetch_messages(session_factory, conv.id)]
    assert len(before) == 3  # prompt, error reply, answer

    again = _Recorder()
    ws = await _turn(
        session_factory, user, _frame(conv.id, retry_of=error["user_message_id"]), again
    )

    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]
    assert again.calls == []
    assert [m.id for m in await _fetch_messages(session_factory, conv.id)] == before


@pytest.mark.asyncio
async def test_a_retry_after_a_pause_is_allowed_and_a_second_resend_refused(session_factory):
    """A consent pause stores no reply, so its prompt stays retryable; once
    that retry has answered it, a second resend (the consent resend firing
    twice) is refused."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    sup = _Recorder(
        CredentialRequired(uuid.uuid4(), "Depot", "bearer"),
        SupervisorResult(response="Done."),
    )
    ws = await _turn(session_factory, user, _frame(conv.id), sup)
    (pause,) = ws.frames_of_type("needs_credential")

    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=pause["user_message_id"]), sup)
    assert ws.frames_of_type("error") == []
    assert len(sup.calls) == 2

    again = _Recorder()
    ws = await _turn(
        session_factory, user, _frame(conv.id, retry_of=pause["user_message_id"]), again
    )
    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]
    assert again.calls == []
    assert len(await _fetch_messages(session_factory, conv.id)) == 2


# ===========================================================================
# retryable / wrote_tools / user_message_id on the error frame
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "code", "retryable"),
    [
        (LLMTransientError("gpt-x", status_code=503, attempts=2), "llm_transient", True),
        (RouteSelectionError("bad pick"), "routing_error", True),
        (ValueError("boom"), "internal_error", True),
        (OAuthTransientError("idp down"), "oauth_transient_error", True),
        (RBACDeniedError("denied", persona_name="p"), "rbac_denied", False),
        (ProfileDeniedError("denied", profile_name="x"), "profile_denied", False),
        (SkillNotInvocableError("not offered"), "skill_not_invocable", False),
        (McpCallError("upstream 400", status_code=400), "tool_error", False),
    ],
)
async def test_error_frame_retryable_by_code_class(session_factory, exc, code, retryable):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    ws = await _turn(session_factory, user, _frame(conv.id), _Recorder(exc))

    (error,) = ws.frames_of_type("error")
    stored = await _fetch_messages(session_factory, conv.id)
    assert (error["code"], error["retryable"]) == (code, retryable)
    assert error["user_message_id"] == str(stored[0].id)
    assert error["wrote_tools"] == []


@pytest.mark.asyncio
async def test_input_errors_are_not_retryable_and_name_no_message(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    ws = await _turn(session_factory, user, _frame(conv.id, message="   "), _Recorder())
    assert ws.frames_of_type("error") == [
        {
            "type": "error",
            "code": "empty_message",
            "detail": "Empty message",
            "retryable": False,
            "wrote_tools": [],
            "skills_changed": False,
            "workspace_daemons_restarted": False,
            "user_message_id": None,
        }
    ]
    frame = _frame(conv.id)
    frame["attachments"] = [{"media_type": "image/png", "data": "aGk="}]  # retired
    ws = await _turn(session_factory, user, frame, _Recorder())
    (error,) = ws.frames_of_type("error")
    assert (error["code"], error["retryable"], error["user_message_id"]) == (
        "invalid_input",
        False,
        None,
    )


@pytest.mark.asyncio
async def test_error_frame_lists_the_writes_the_turn_dispatched(session_factory):
    """`wrote_tools` is the turn's record of dispatched writes — what the
    subagent appends to `turn_dispatched_writes` (its own behaviour is
    covered in test_turn_dispatched_writes.py) — read when the turn fails."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    def _writes_then_fails(**_kwargs):
        recorder = turn_dispatched_writes.get()
        assert recorder is not None, "chat.py sets the turn's record"
        accounts, mail = uuid.uuid4(), uuid.uuid4()
        recorder.record(accounts, "create_order", "Inventory")
        recorder.record(mail, "send_email", "Mail")
        recorder.record(accounts, "create_order", "Inventory")  # once per (server, tool)
        recorder.record(mail, "create_order", "Mail")  # same name, other server
        return LLMTransientError("gpt-x", status_code=503, attempts=2)

    ws = await _turn(session_factory, user, _frame(conv.id), _Recorder(_writes_then_fails))

    (error,) = ws.frames_of_type("error")
    assert error["wrote_tools"] == [
        "create_order (Inventory)",
        "send_email (Mail)",
        "create_order (Mail)",
    ]
    assert error["retryable"] is True
    # The record is the turn's own: reset once the turn ends.
    assert turn_dispatched_writes.get() is None


@pytest.mark.asyncio
async def test_a_turn_starts_with_an_empty_write_record(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    seen: list = []

    def _peek_then_fail(**_kwargs):
        recorder = turn_dispatched_writes.get()
        seen.append(None if recorder is None else recorder.labels)
        return ValueError("boom")

    await _turn(session_factory, user, _frame(conv.id), _Recorder(_peek_then_fail))
    await _turn(session_factory, user, _frame(conv.id, message="again"), _Recorder(_peek_then_fail))
    assert seen == [[], []]


@pytest.mark.asyncio
async def test_retry_runs_the_gate_on_the_stored_attachments(session_factory):
    """A retry's stored attachment still meets the modality gate — the
    selection may have changed since the prompt was first sent."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    sup = _Recorder(LLMTransientError("gpt-x", status_code=503, attempts=2))
    ws = await _turn(
        session_factory,
        user,
        _frame(conv.id, attachment_ids=await _uploaded(user, conv.id, _png_attachment())),
        sup,
    )
    (error,) = ws.frames_of_type("error")

    with patch("backend.api.chat.get_answering_modalities", AsyncMock(return_value={"text"})):
        refused = MagicMock()
        ws = await _turn(
            session_factory, user, _frame(conv.id, retry_of=error["user_message_id"]), refused
        )
    assert [f["code"] for f in ws.frames_of_type("error")] == ["model_no_image_support"]
    refused.assert_not_called()
    assert len(await _fetch_messages(session_factory, conv.id)) == 2


# ===========================================================================
# Pause frames, attachment order, clarification,
# late failures, frame timing, unreadable attachments
# ===========================================================================


@pytest.mark.asyncio
async def test_pause_frames_carry_the_writes_already_dispatched(session_factory):
    """A write dispatched before a consent or credential pause shows in the
    pause frame's `wrote_tools` — the client must not resend silently."""
    user = await _make_user(session_factory)
    server = await _oauth_server(session_factory)
    server_id = uuid.uuid4()

    def _write_then(pause):
        def _impl(**_kwargs):
            turn_dispatched_writes.get().record(server_id, "create_order", "Inventory")
            return pause

        return _impl

    pauses = {
        "needs_consent": OAuthConsentRequired(
            mcp_server_id=server.id, mcp_server_name=server.display_name, reason="initial"
        ),
        "needs_credential": CredentialRequired(uuid.uuid4(), "Depot", "bearer"),
    }
    for frame_type, pause in pauses.items():
        conv = await _make_conversation(session_factory, user.id)
        ws = await _turn(session_factory, user, _frame(conv.id), _Recorder(_write_then(pause)))
        (frame,) = ws.frames_of_type(frame_type)
        stored = await _fetch_messages(session_factory, conv.id)
        assert frame["wrote_tools"] == ["create_order (Inventory)"], frame_type
        assert frame["retryable"] is True
        assert frame["user_message_id"] == str(stored[0].id)

    # With no write dispatched, the list is empty.
    conv = await _make_conversation(session_factory, user.id)
    ws = await _turn(session_factory, user, _frame(conv.id), _Recorder(pauses["needs_credential"]))
    assert ws.frames_of_type("needs_credential")[0]["wrote_tools"] == []


@pytest.mark.asyncio
async def test_pause_frames_carry_skills_changed(session_factory):
    """A skill written before a consent or credential pause is
    announced on the pause frame, so the client refreshes its Skills."""
    from backend.environments.context import turn_output_collector

    user = await _make_user(session_factory)
    server = await _oauth_server(session_factory)

    def _write_then(pause):
        def _impl(**_kwargs):
            turn_output_collector.get().skills_changed = True
            return pause

        return _impl

    pauses = {
        "needs_consent": OAuthConsentRequired(
            mcp_server_id=server.id, mcp_server_name=server.display_name, reason="initial"
        ),
        "needs_credential": CredentialRequired(uuid.uuid4(), "Depot", "bearer"),
    }
    for frame_type, pause in pauses.items():
        conv = await _make_conversation(session_factory, user.id)
        ws = await _turn(session_factory, user, _frame(conv.id), _Recorder(_write_then(pause)))
        assert ws.frames_of_type(frame_type)[0]["skills_changed"] is True, frame_type
        conv = await _make_conversation(session_factory, user.id)
        ws = await _turn(session_factory, user, _frame(conv.id), _Recorder(pause))
        assert ws.frames_of_type(frame_type)[0]["skills_changed"] is False, frame_type


@pytest.mark.asyncio
async def test_a_multi_file_prompt_is_retried_in_upload_order(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    names = [f"page-{i}.png" for i in range(4)]
    attachments = [
        {
            "media_type": "image/png",
            "data": base64.b64encode(PNG + name.encode()).decode(),
            "filename": name,
        }
        for name in names
    ]
    sup = _Recorder(*[LLMTransientError("gpt-x", status_code=503, attempts=2)] * 4)

    ws = await _turn(
        session_factory,
        user,
        _frame(conv.id, attachment_ids=await _uploaded(user, conv.id, attachments)),
        sup,
    )
    (error,) = ws.frames_of_type("error")
    for _ in range(3):
        await _turn(session_factory, user, _frame(conv.id, retry_of=error["user_message_id"]), sup)

    orders = [[r.filename for r in call["attachment_refs"]] for call in sup.calls]
    assert orders == [names] * 4
    assert [[a.data for a in call["attachments"]] for call in sup.calls[1:]] == [
        [PNG + n.encode() for n in names]
    ] * 3


@pytest.mark.asyncio
async def test_a_retried_clarification_answer_keeps_its_framing(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    sup = _Recorder(
        SupervisorResult(response="Which account?", clarification_request="Which account?"),
        LLMTransientError("gpt-x", status_code=503, attempts=2),
        SupervisorResult(response="Paid from savings."),
        SupervisorResult(response="Anything else?"),
    )
    await _turn(session_factory, user, _frame(conv.id, message="pay the invoice"), sup)
    ws = await _turn(session_factory, user, _frame(conv.id, message="the savings one"), sup)
    (error,) = ws.frames_of_type("error")
    await _turn(session_factory, user, _frame(conv.id, retry_of=error["user_message_id"]), sup)
    await _turn(session_factory, user, _frame(conv.id, message="thanks"), sup)

    framed = (
        "The user originally asked: 'pay the invoice'. "
        "They were asked to clarify: 'Which account?'. "
        "They now answered: 'the savings one'."
    )
    assert sup.calls[1]["message"] == framed  # the failed attempt
    assert sup.calls[2]["message"] == framed  # its retry: same framing
    assert sup.calls[3]["message"] == "thanks"  # answered -> cleared
    async with session_factory() as s:
        refreshed = await s.get(Conversation, conv.id)
        assert refreshed.pending_clarification is None


@pytest.mark.asyncio
async def test_a_clarification_answered_first_time_is_framed_then_cleared(session_factory):
    """A plain (non-retry) answer behaves as before: framed, and the
    question cleared once answered."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    sup = _Recorder(
        SupervisorResult(response="Which account?", clarification_request="Which account?"),
        SupervisorResult(response="Paid."),
        SupervisorResult(response="Bye."),
    )
    await _turn(session_factory, user, _frame(conv.id, message="pay the invoice"), sup)
    await _turn(session_factory, user, _frame(conv.id, message="savings"), sup)
    await _turn(session_factory, user, _frame(conv.id, message="thanks"), sup)
    assert sup.calls[1]["message"].startswith("The user originally asked: 'pay the invoice'.")
    assert sup.calls[2]["message"] == "thanks"


@pytest.mark.asyncio
async def test_a_failure_after_the_answer_was_stored_is_not_retryable(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    sup = _Recorder(SupervisorResult(response="Done."))
    with patch("backend.api.chat.extract_tool_result_images", side_effect=RuntimeError("late")):
        ws = await _turn(session_factory, user, _frame(conv.id), sup)
    (error,) = ws.frames_of_type("error")
    assert (error["code"], error["retryable"]) == ("internal_error", False)


class _RecordingWebSocket(FakeWebSocket):
    """Records, at the moment each closing frame is sent, how many messages
    the conversation already has stored."""

    def __init__(self, maker, conversation_id) -> None:
        super().__init__()
        self.maker = maker
        self.conversation_id = conversation_id
        self.stored_at_send: dict[str, int] = {}

    async def send_json(self, data: dict) -> None:
        if data.get("type") == "error":
            self.stored_at_send["error"] = len(
                await _fetch_messages(self.maker, self.conversation_id)
            )
        await super().send_json(data)


@pytest.mark.asyncio
async def test_the_error_frame_is_sent_after_the_error_reply_is_stored(session_factory):
    from backend.api import chat as chat_module

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    ws = _RecordingWebSocket(session_factory, conv.id)
    sup = _Recorder(LLMTransientError("gpt-x", status_code=503, attempts=2))

    async def _impl(**kwargs):
        return await sup(**kwargs)

    async with session_factory() as db:
        with _patched_supervisor(_impl):
            await chat_module._process_turn(ws, user, db, _frame(conv.id))
    await _drain_background_tasks()

    assert ws.stored_at_send == {"error": 2}  # the prompt AND its error reply


@pytest.mark.asyncio
async def test_a_retry_is_refused_when_an_attachment_cannot_be_decrypted(session_factory):
    from backend.db.constants import StorageBackend
    from backend.storage import get_blob_store_for_backend

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    sup = _Recorder(LLMTransientError("gpt-x", status_code=503, attempts=2))
    ws = await _turn(
        session_factory,
        user,
        _frame(conv.id, attachment_ids=await _uploaded(user, conv.id, _png_attachment())),
        sup,
    )
    (error,) = ws.frames_of_type("error")
    async with session_factory() as s:
        att = (await s.execute(select(MessageAttachment))).scalars().all()
        att = [a for a in att if str(a.message_id) == error["user_message_id"]][0]
    # Corrupt the stored ciphertext: the file is there, the decrypt fails.
    get_blob_store_for_backend(StorageBackend(att.storage_backend)).put(
        att.object_key, b"not pgp ciphertext"
    )

    again = _Recorder()
    ws = await _turn(
        session_factory, user, _frame(conv.id, retry_of=error["user_message_id"]), again
    )
    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]
    assert again.calls == []
    assert len(await _fetch_messages(session_factory, conv.id)) == 2
