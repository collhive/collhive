"""The server decides a reloaded prompt's ↻ Retry.

`retry_eligibility` is the ONE rule: `load_retry_target` enforces it for a
`retry_of` frame, and `get_conversation_detail` lists it on the latest user
message (`MessageOut.retry`). Covered here:

- `wrote_tools` read back from the audit trail — the `tool_called` rows of
  the prompt's attempts (written only for a call that reached the MCP
  dispatch, never for a caught repeat), with the classification the
  turn recorded; `null` when it cannot be determined;
- an access refusal (`rbac_denied`) is not retryable;
- a prompt that may still be running on another connection (no reply, no
  audit row, recent) is refused, then allowed once older than
  `CHAT_TURN_MAX_RUNNING_SECONDS`; a dropped connection writes the audit row
  that ends that wait;
- the listing and the enforcement agree, state by state.
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.agents.groups.base import TurnWrites, turn_dispatched_writes
from backend.agents.llm import LLMTransientError
from backend.agents.supervisor import RBACDeniedError, SupervisorResult
from backend.constants import CHAT_TURN_MAX_RUNNING_SECONDS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
    TraceEventType,
)
from backend.db.models.conversations import Conversation, Message
from backend.db.models.governance import AgentTraceEvent, AuditEvent, AuditToolCallStep
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._conversations_persistence import (
    RetryNotAllowed,
    load_retry_target,
    retry_eligibility,
)
from backend.telemetry.writer import drain_pending_writes
from backend.tests.integration.test_failed_turn_persistence import (
    _get_conversation_detail,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_repeat_call_guard import (
    _READ,
    _WRITE,
    _run_subagent,
    _Script,
    _world,
    db,  # noqa: F401 — pytest fixture
)
from backend.tests.integration.test_retry_of import _frame, _Recorder, _turn

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# wrote_tools from the audit trail (real subagent run, transactional db)
# ---------------------------------------------------------------------------


async def _prompt_with_error_reply(
    db_: AsyncSession, user_id: uuid.UUID, audit_event_id: uuid.UUID, *, audited: bool = True
) -> tuple[Conversation, Message]:
    """A conversation whose latest prompt failed: the prompt, an error
    reply linked to *audit_event_id*, and (when *audited*) that audit row."""
    conv = Conversation(user_id=user_id)
    db_.add(conv)
    await db_.flush()
    prompt = Message(
        conversation_id=conv.id,
        sequence=1,
        role="user",
        content=await encrypt_message_content(db_, "bill them", user_id),
    )
    reply = Message(
        conversation_id=conv.id,
        sequence=2,
        role="assistant",
        content=await encrypt_message_content(db_, "The model is down.", user_id),
        audit_event_id=audit_event_id,
    )
    db_.add_all([prompt, reply])
    if audited:
        db_.add(
            AuditEvent(
                id=audit_event_id,
                user_id=user_id,
                user_role="user",
                status=AuditStatus.ERROR,
                conversation_id=conv.id,
            )
        )
    await db_.flush()
    return conv, prompt


async def _run_recorded(db_, w, persona, calls) -> uuid.UUID:
    """The subagent run of a chat turn (its write record set), as the
    turn's audit event."""
    token = turn_dispatched_writes.set(TurnWrites())
    try:
        _result, _mcp, audit_event_id = await _run_subagent(db_, w, persona, _Script(calls))
    finally:
        turn_dispatched_writes.reset(token)
    await drain_pending_writes()
    return audit_event_id


@pytest.mark.asyncio
async def test_wrote_tools_lists_a_dispatched_write_not_a_read_or_a_caught_repeat(db):  # noqa: F811
    w, persona = await _world(db, {"create_order": _WRITE, "list_items": _READ})
    audit_event_id = await _run_recorded(
        db,
        w,
        persona,
        [
            ("list_items", {}),
            ("create_order", {"amount": 10}),
            ("create_order", {"amount": 10}),  # identical: a caught repeat
        ],
    )
    # The marker: one `tool_called` row per dispatched call — the caught
    # repeat has a step row ("Not dispatched…") but no `tool_called` row.
    called = (
        (
            await db.execute(
                select(AgentTraceEvent).where(
                    AgentTraceEvent.audit_event_id == audit_event_id,
                    AgentTraceEvent.event_type == TraceEventType.TOOL_CALLED.value,
                )
            )
        )
        .scalars()
        .all()
    )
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
    assert sorted(c.payload["tool"] for c in called) == ["create_order", "list_items"]
    assert len(steps) == 3
    assert any(s.response_summary.startswith("Not dispatched") for s in steps)

    _conv, prompt = await _prompt_with_error_reply(db, w.user.id, audit_event_id)
    result = await retry_eligibility(db, prompt.conversation_id, prompt)
    assert result.allowed is True
    assert result.wrote_tools == ["create_order (Inventory)"]


@pytest.mark.asyncio
async def test_wrote_tools_is_empty_when_only_reads_ran(db):  # noqa: F811
    w, persona = await _world(db, {"list_items": _READ, "mystery": None})
    audit_event_id = await _run_recorded(
        db, w, persona, [("list_items", {}), ("mystery", {"x": 1})]
    )
    _conv, prompt = await _prompt_with_error_reply(db, w.user.id, audit_event_id)
    result = await retry_eligibility(db, prompt.conversation_id, prompt)
    assert (result.allowed, result.wrote_tools) == (True, [])


@pytest.mark.asyncio
async def test_wrote_tools_is_null_when_it_cannot_be_determined(db):  # noqa: F811
    w, _persona = await _world(db, {"create_order": _WRITE})

    # A reply whose audit row is missing cannot be told from an answer:
    # fail-closed, not retryable (the unanswered rule).
    _conv, prompt = await _prompt_with_error_reply(db, w.user.id, uuid.uuid4(), audited=False)
    result = await retry_eligibility(db, prompt.conversation_id, prompt)
    assert (result.allowed, result.wrote_tools) == (False, None)

    # A `tool_called` row with no classification (a pre- turn).
    audit_event_id = uuid.uuid4()
    _conv, prompt = await _prompt_with_error_reply(db, w.user.id, audit_event_id)
    db.add(
        AgentTraceEvent(
            audit_event_id=audit_event_id,
            sequence=0,
            event_type=TraceEventType.TOOL_CALLED.value,
            actor="subagent",
            payload={"tool": "create_order", "arguments": {}},
        )
    )
    await db.flush()
    result = await retry_eligibility(db, prompt.conversation_id, prompt)
    assert (result.allowed, result.wrote_tools) == (True, None)


# ---------------------------------------------------------------------------
# allowed: access refusal, in-flight prompts (chat path, committed sessions)
# ---------------------------------------------------------------------------


async def _latest_retry(user, conversation_id):
    detail = await _get_conversation_detail(user, conversation_id)
    latest_user = [m for m in detail.messages if m.role == "user"][-1]
    assert all(m.retry is None for m in detail.messages if m is not latest_user)
    return latest_user, latest_user.retry


@pytest.mark.asyncio
async def test_an_access_refusal_is_not_retryable(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _turn(
        session_factory,
        user,
        _frame(conv.id),
        _Recorder(RBACDeniedError("denied", persona_name="p")),
    )

    prompt, retry = await _latest_retry(user, conv.id)
    assert retry is not None and retry.allowed is False

    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), _Recorder())
    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]


@pytest.mark.asyncio
async def test_a_failed_prompt_lists_its_retry(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _turn(
        session_factory,
        user,
        _frame(conv.id),
        _Recorder(LLMTransientError("gpt-x", status_code=503, attempts=2)),
    )
    _prompt, retry = await _latest_retry(user, conv.id)
    # No tool ran: an empty list (determined), not null.
    assert (retry.allowed, retry.running, retry.wrote_tools) == (True, False, [])


async def _store_prompt_only(maker, user, conversation_id, *, age: timedelta) -> Message:
    """A prompt with no reply and no audit row — what a prompt still
    running on another connection looks like — stored *age* ago."""
    async with maker() as s:
        conv = await s.get(Conversation, conversation_id)
        msg = Message(
            conversation_id=conv.id,
            sequence=1,
            role="user",
            content=await encrypt_message_content(s, "long question", user.id),
        )
        s.add(msg)
        await s.flush()
        await s.execute(
            update(Message).where(Message.id == msg.id).values(created_at=datetime.now(UTC) - age)
        )
        await s.commit()
        return msg


@pytest.mark.asyncio
async def test_a_prompt_that_may_still_be_running_is_not_retried(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    prompt = await _store_prompt_only(session_factory, user, conv.id, age=timedelta(seconds=5))

    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.running) == (False, True)
    sup = _Recorder()
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), sup)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["retry_not_allowed"]
    assert sup.calls == []

    # Older than any turn can run: it is no longer running — retryable,
    # with its writes undeterminable (no attempt was audited).
    async with session_factory() as s:
        await s.execute(
            update(Message)
            .where(Message.id == prompt.id)
            .values(
                created_at=datetime.now(UTC) - timedelta(seconds=CHAT_TURN_MAX_RUNNING_SECONDS + 5)
            )
        )
        await s.commit()
    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.running, retry.wrote_tools) == (True, False, None)
    ok = _Recorder(SupervisorResult(response="answered at last"))
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=prompt.id), ok)
    assert ws.frames_of_type("error") == []
    assert len(ok.calls) == 1


@pytest.mark.asyncio
async def test_a_dropped_connection_writes_the_audit_row_that_ends_the_wait(session_factory):
    """The server cancels a turn whose socket dropped (FrameRouter): its
    `finally` still writes the audit row, so the prompt is retryable at once."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def _cancelled(**_kwargs):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _turn(session_factory, user, _frame(conv.id), _cancelled)
    await drain_pending_writes()
    async with session_factory() as s:
        audited = (
            (await s.execute(select(AuditEvent).where(AuditEvent.conversation_id == conv.id)))
            .scalars()
            .all()
        )
    assert len(audited) == 1

    _p, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.running, retry.wrote_tools) == (True, False, [])


# ---------------------------------------------------------------------------
# One rule: the listing and the enforcement agree
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        "failed",
        "answered",
        "rbac_denied",
        "paused",
        "running",
        "old_unanswered",
        "tool_error",
        "skill_not_invocable",
    ],
)
async def test_listing_and_enforcement_agree(session_factory, state):
    from backend.services.mcp_credentials import CredentialRequired

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    outcomes = {
        "failed": LLMTransientError("gpt-x", status_code=503, attempts=2),
        "answered": SupervisorResult(response="done"),
        "rbac_denied": RBACDeniedError("denied", persona_name="p"),
        "paused": CredentialRequired(uuid.uuid4(), "Depot", "bearer"),
        "tool_error": _failure("tool_error"),
        "skill_not_invocable": _failure("skill_not_invocable"),
    }
    if state in outcomes:
        await _turn(session_factory, user, _frame(conv.id), _Recorder(outcomes[state]))
    else:
        age = (
            timedelta(seconds=5)
            if state == "running"
            else timedelta(seconds=CHAT_TURN_MAX_RUNNING_SECONDS + 5)
        )
        await _store_prompt_only(session_factory, user, conv.id, age=age)

    prompt, retry = await _latest_retry(user, conv.id)
    async with session_factory() as s:
        # The shared rule first: an allowed enforcement claims the prompt
        # after which it reads as running.
        msg = await s.get(Message, prompt.id)
        shared = await retry_eligibility(s, conv.id, msg)
        try:
            await load_retry_target(s, conv.id, user.id, prompt.id)
            enforced = True
        except RetryNotAllowed:
            enforced = False
    expected = {
        "failed": True,
        "answered": False,
        "rbac_denied": False,
        "paused": True,
        "running": False,
        "old_unanswered": True,
        "tool_error": False,
        "skill_not_invocable": False,
    }[state]
    assert (retry.allowed, enforced, shared.allowed) == (expected, expected, expected)


# ---------------------------------------------------------------------------
# The recorded error code (migration 0121) decides a reloaded Retry
# ---------------------------------------------------------------------------


def _failure(name: str):
    from backend.agents.groups.base import NoSkillsConfiguredError, UndeclaredToolError
    from backend.agents.supervisor import (
        AttachmentsUnreadableError,
        PersonaSelectionRequiredError,
        RouteSelectionError,
        SkillNotInvocableError,
    )
    from backend.identity.tokens import OAuthTransientError
    from backend.mcp_client.client import McpCallError
    from backend.oauth.consent import OAuthConsentRequired

    return {
        # not retryable
        "skill_not_invocable": SkillNotInvocableError("x"),
        "no_skills": NoSkillsConfiguredError("x"),
        "tool_error": McpCallError("upstream 400", status_code=400),
        "persona_required": PersonaSelectionRequiredError("x", had_selection=True),
        "undeclared_tool": UndeclaredToolError("x"),
        "model_no_image_support": AttachmentsUnreadableError("x", document=False, by_backup=False),
        "oauth_server_not_found": OAuthConsentRequired(
            mcp_server_id=uuid.uuid4(), mcp_server_name="ghost", reason="initial"
        ),
        # retryable
        "llm_transient": LLMTransientError("gpt-x", status_code=503, attempts=2),
        "routing_error": RouteSelectionError("x"),
        "oauth_transient_error": OAuthTransientError("idp down"),
        "internal_error": ValueError("boom"),
    }[name]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "allowed"),
    [
        ("skill_not_invocable", False),
        ("no_skills", False),
        ("tool_error", False),
        ("persona_required", False),
        ("undeclared_tool", False),
        ("model_no_image_support", False),
        ("oauth_server_not_found", False),
        ("llm_transient", True),
        ("routing_error", True),
        ("oauth_transient_error", True),
        ("internal_error", True),
    ],
)
async def test_a_reloaded_failure_is_retryable_by_its_recorded_code(session_factory, code, allowed):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    ws = await _turn(session_factory, user, _frame(conv.id), _Recorder(_failure(code)))
    (frame,) = ws.frames_of_type("error")
    assert (frame["code"], frame["retryable"]) == (code, allowed)

    prompt, retry = await _latest_retry(user, conv.id)
    # The listing says what the live frame said...
    assert retry.allowed is allowed
    # ...and the enforcement agrees.
    async with session_factory() as s:
        try:
            await load_retry_target(s, conv.id, user.id, prompt.id)
            enforced = True
        except RetryNotAllowed:
            enforced = False
    assert enforced is allowed


# ---------------------------------------------------------------------------
# The invoked `/` skill survives a pause or a dropped connection
# ---------------------------------------------------------------------------


def _routes_skill_then(outcome, skill_id: uuid.UUID):
    """A Supervisor run that routes the invoked skill (its `group_routed`
    trace row, as the real Supervisor writes it) and then pauses / drops."""
    from backend.telemetry.writer import write_trace_event

    async def _impl(**kwargs):
        write_trace_event(
            kwargs["audit_event_id"],
            0,
            TraceEventType.GROUP_ROUTED,
            "supervisor",
            {
                "persona_id": str(uuid.uuid4()),
                "persona_name": "Finance",
                "reason": "skill_invoked",
                "skill_id": str(skill_id),
            },
        )
        raise outcome

    return _impl


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["credential_pause", "disconnect"])
async def test_the_invoked_skill_is_listed_for_a_retry(session_factory, ending):
    from backend.services.mcp_credentials import CredentialRequired

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    skill_id = uuid.uuid4()
    outcome = (
        CredentialRequired(uuid.uuid4(), "Depot", "bearer")
        if ending == "credential_pause"
        else asyncio.CancelledError()
    )
    frame = {**_frame(conv.id), "skill_id": str(skill_id)}
    if ending == "disconnect":
        with pytest.raises(asyncio.CancelledError):
            await _turn(session_factory, user, frame, _routes_skill_then(outcome, skill_id))
    else:
        await _turn(session_factory, user, frame, _routes_skill_then(outcome, skill_id))
    await drain_pending_writes()

    _prompt, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.skill_id) == (True, skill_id)


@pytest.mark.asyncio
async def test_a_failure_before_routing_keeps_the_invoked_skill_too(session_factory):
    """No `group_routed` row: the `turn_error` row carries the skill."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    skill_id = uuid.uuid4()
    await _turn(
        session_factory,
        user,
        {**_frame(conv.id), "skill_id": str(skill_id)},
        _Recorder(LLMTransientError("gpt-x", status_code=503, attempts=2)),
    )
    _prompt, retry = await _latest_retry(user, conv.id)
    assert (retry.allowed, retry.skill_id) == (True, skill_id)
