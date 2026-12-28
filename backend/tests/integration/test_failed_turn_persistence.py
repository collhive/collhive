"""Integration tests for failed-turn persistence (web-chat-failed-turn-persistence-tests).

Backend portion only — the frontend (`packages/chat-ui/`) hydration/rendering assertions
are intentionally out of scope here (Playwright/frontend-agent territory).

Covers two surfaces:

1. `backend/api/chat.py::_process_turn` — error/denial branches persist an assistant
   `messages` row whose *decrypted* content is the error detail, linked via
   `audit_event_id` to the turn's audit row; the audit `response_summary` carries the
   error detail. `needs_consent` and a mid-turn `WebSocketDisconnect` persist NO
   assistant message. Success / clarification persist the real response unchanged.

2. `backend/api/conversations.py::get_conversation` — `MessageOut.is_error` is true for
   linked audit status `error` and `rbac_denied`, false for `success` /
   `clarification_requested`; pre-failure trace events come back on the failed message.

Sessions are *committed* (not transactional): `_process_turn` rolls back `db` on the
error path and the audit/trace writers open their own sessions via `AsyncSessionLocal`.
The schema is wiped by `applied_migrations` at session start, so committed rows are fine.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.groups.base import NoSkillsConfiguredError
from backend.agents.llm import LLMTransientError
from backend.agents.supervisor import (
    RBACDeniedError,
    RouteSelectionError,
    SupervisorResult,
)
from backend.constants import PERSONA_REQUIRED_NEVER_SELECTED_DETAIL
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
    TraceEventType,
)
from backend.db.models.conversations import Conversation, Message
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.db.models.identity import User
from backend.identity.tokens import OAuthTransientError
from backend.oauth.consent import OAuthConsentRequired
from backend.services._conversations_crypto import decrypt_message_content
from backend.services.mcp_credentials import CredentialRequired

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    """Yield a fresh-engine async_sessionmaker; dispose the engine on teardown."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Fake transport
# ---------------------------------------------------------------------------


class FakeWebSocket:
    """Records every frame sent by the handler; raises on send when `dead` is set."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.dead = False

    async def send_json(self, data: dict) -> None:
        if self.dead:
            # Mirror Starlette's "send after close" failure mode.
            raise RuntimeError("Cannot call 'send' once a close message has been sent")
        self.sent.append(data)

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


# ---------------------------------------------------------------------------
# Committed fixture builders
# ---------------------------------------------------------------------------


async def _make_user(maker: async_sessionmaker) -> User:
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _make_conversation(maker: async_sessionmaker, user_id: uuid.UUID) -> Conversation:
    async with maker() as session:
        conv = Conversation(user_id=user_id)
        session.add(conv)
        await session.commit()
        await session.refresh(conv)
        return conv


async def _drain_background_tasks() -> None:
    """Let fire-and-forget audit/trace writer tasks run to completion."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _fetch_messages(maker: async_sessionmaker, conversation_id: uuid.UUID) -> list[Message]:
    async with maker() as session:
        rows = (
            (
                await session.execute(
                    select(Message)
                    .where(Message.conversation_id == conversation_id)
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


async def _fetch_audit(maker: async_sessionmaker, audit_event_id: uuid.UUID) -> AuditEvent | None:
    async with maker() as session:
        return (
            await session.execute(select(AuditEvent).where(AuditEvent.id == audit_event_id))
        ).scalar_one_or_none()


def _patched_supervisor(run_impl):
    """Patch `backend.api.chat.Supervisor` so .run() delegates to `run_impl`.

    `run_impl(**kwargs)` is the async body — it receives the same kwargs the real
    Supervisor.run() gets (notably `audit_event_id`), so a test can both raise an
    exception type AND, before raising, write trace rows against that audit id.
    """
    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=run_impl)
    mock_cls = MagicMock(return_value=mock_sup)
    return patch("backend.api.chat.Supervisor", mock_cls)


async def _run_turn(maker, user, conversation, run_impl, *, message="hello"):
    """Drive _process_turn for one turn against a committed session; return (ws, audit_id)."""
    from backend.api import chat as chat_module

    ws = FakeWebSocket()
    captured: dict = {}

    async def _wrapped(**kwargs):
        captured["audit_event_id"] = kwargs.get("audit_event_id")
        return await run_impl(**kwargs)

    async with maker() as db:
        # reload the conversation into this session
        conv = await db.get(Conversation, conversation.id)
        with _patched_supervisor(_wrapped):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": message, "conversation_id": str(conv.id)},
            )
    await _drain_background_tasks()
    return ws, captured.get("audit_event_id")


# ---------------------------------------------------------------------------
# Error-branch run_impl factories
# ---------------------------------------------------------------------------


def _raises(exc):
    async def _impl(**kwargs):
        raise exc

    return _impl


def _returns(result: SupervisorResult):
    async def _impl(**kwargs):
        return result

    return _impl


# ===========================================================================
# Persistence — terminal error / denial branches persist an assistant row
# ===========================================================================


@pytest.mark.asyncio
async def test_internal_error_persists_error_message(session_factory):
    """A turn raising a bare Exception persists an assistant row with the error detail."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    ws, audit_id = await _run_turn(session_factory, user, conv, _raises(ValueError("boom")))

    msgs = await _fetch_messages(session_factory, conv.id)
    # user message + assistant error message
    assert [m.role for m in msgs] == ["user", "assistant"]
    assistant = msgs[1]
    assert assistant.audit_event_id == audit_id
    plaintext = None
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, assistant.content, user.id)
    assert plaintext == "An internal error occurred"

    # error frame went to the client
    assert ws.frames_of_type("error")[0]["code"] == "internal_error"

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit is not None
    assert audit.status == AuditStatus.ERROR
    assert audit.response_summary == "An internal error occurred"


@pytest.mark.asyncio
async def test_rbac_denied_persists_access_denied(session_factory):
    """RBACDeniedError persists 'Access denied' and an rbac_denied audit row.

    a Supervisor-level denial ("a selected persona
    offers the routed skill" — raised before any tool call) carries
    `persona_name` on the exception — drives the
    REAL `_process_turn` (via the patched `Supervisor.run`, same as every
    other test in this file) and asserts the turn-level `audit_tool_calls`
    row's `skill_group` is populated from it while `skill_name` stays NULL
    (no skill was ever selected at this denial point) — the group-level row
    of ARCHITECTURE's "Field population by status" matrix. Before the fix,
        `sup_result` was still None when this audit row was written, so
    BOTH columns were NULL regardless of what the exception carried; this
    is the live-path test (the direct
    `write_audit_event`-call test in test_telemetry.py couldn't see this
    gap — it hand-builds the payload rather than driving chat.py)."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    ws, audit_id = await _run_turn(
        session_factory,
        user,
        conv,
        _raises(
            RBACDeniedError(
                "No selected persona offers skill 'x' any more",
                persona_name="finance",
            )
        ),
    )

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    assert plaintext == "Access denied"
    assert msgs[1].audit_event_id == audit_id

    error_frame = ws.frames_of_type("error")[0]
    assert error_frame["code"] == "rbac_denied"
    assert error_frame["detail"] == "Access denied"

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.RBAC_DENIED
    assert audit.response_summary == "Access denied"
    # The admin-facing audit row carries the persona.
    assert audit.skill_group == "finance"
    # No skill_name was carried on this exception.
    assert audit.skill_name is None


def test_rbac_denied_error_is_one_canonical_class():
    """The Supervisor's and the Subagent's RBACDeniedError are the SAME class.

    Regression guard for a live bug: they used to be two different classes with
    the same name (supervisor.py + groups/base.py). chat.py imported only the
    supervisor's, so a *skill*-level denial was not caught by
    `except RBACDeniedError` and fell through to the generic handler. Anyone
    re-introducing a second class fails here.
    """
    import backend.api.chat as chat_module
    from backend.agents.exceptions import RBACDeniedError as Canonical
    from backend.agents.groups.base import RBACDeniedError as SubagentSide
    from backend.agents.supervisor import RBACDeniedError as SupervisorSide

    assert SupervisorSide is Canonical
    assert SubagentSide is Canonical
    assert chat_module.RBACDeniedError is Canonical


@pytest.mark.asyncio
async def test_skill_level_rbac_denial_produces_rbac_denied_not_internal_error(session_factory):
    """A SKILL-level denial (raised by groups/base.py) is handled as rbac_denied.

    This is the regression test for the duplicate-RBACDeniedError bug. Before the
    fix, `backend.agents.groups.base.RBACDeniedError` was a DIFFERENT class from
    the one chat.py caught, so this turn produced:
        frame code   = "internal_error"   (not "rbac_denied")
        audit status = AuditStatus.ERROR  (not RBAC_DENIED)
    making skill-level denials invisible to an admin querying denials, and
    contradicting ARCHITECTURE's "Field population by status" matrix.

    This test also covers the skill-level denial site
    (`_check_dispatch_guards` in groups/base.py) now carries `persona_name`
    (was `group_name`)/`skill_name` on the exception, and
    asserts BOTH halves of the fix on
    the SAME denied turn — the admin-facing
    `audit_tool_calls` row is now populated (`skill_group`/`skill_name`
    both non-NULL — the "rbac_denied (skill-level)" row of ARCHITECTURE's
    matrix) while the three employee-facing channels are UNCHANGED and
    must never gain the skill's name: the WS `error` frame (any frame at
    all, not just the first), the persisted assistant message, and the
    turn's audit `response_summary`.
    """
    from backend.agents.groups.base import RBACDeniedError as SubagentRBACDeniedError

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    # The exception carries the skill name (for the admin audit trail)
    # — the user-facing frame must NOT leak it (skill-name redaction
    # at the render layer).
    ws, audit_id = await _run_turn(
        session_factory,
        user,
        conv,
        _raises(
            SubagentRBACDeniedError(
                "Role does not grant access to skill 'secret-skill'",
                persona_name="finance",
                skill_name="secret-skill",
            )
        ),
    )

    error_frames = ws.frames_of_type("error")
    assert error_frames[0]["code"] == "rbac_denied"
    assert error_frames[0]["detail"] == "Access denied"
    # Redaction: the denied skill's name must never reach the client,
    # in ANY frame sent this turn — not just the first error frame.
    assert "secret-skill" not in str(ws.sent)

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit is not None
    assert audit.status == AuditStatus.RBAC_DENIED
    assert audit.response_summary == "Access denied"
    # The admin-facing audit row now carries both the denied skill
    # and its group — the "rbac_denied (skill-level)" row of ARCHITECTURE's
    # Field-population matrix.
    assert audit.skill_group == "finance"
    assert audit.skill_name == "secret-skill"

    # The assistant row persists the redacted detail, not the raw exception text.
    msgs = await _fetch_messages(session_factory, conv.id)
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    assert plaintext == "Access denied"
    assert "secret-skill" not in plaintext


@pytest.mark.asyncio
async def test_routing_error_persists_error_message(session_factory):
    """RouteSelectionError persists an error message; audit status == error."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    ws, audit_id = await _run_turn(
        session_factory, user, conv, _raises(RouteSelectionError("bad skill"))
    )

    msgs = await _fetch_messages(session_factory, conv.id)
    assert len(msgs) == 2
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    expected = "Could not route your request. Please try again."
    assert plaintext == expected
    assert msgs[1].audit_event_id == audit_id

    assert ws.frames_of_type("error")[0]["code"] == "routing_error"

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.ERROR
    assert audit.response_summary == expected


@pytest.mark.asyncio
async def test_llm_transient_persists_error_message(session_factory):
    """LLMTransientError persists an error message; audit status == error."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    ws, audit_id = await _run_turn(
        session_factory,
        user,
        conv,
        _raises(LLMTransientError("gpt-x", status_code=503, attempts=2)),
    )

    msgs = await _fetch_messages(session_factory, conv.id)
    assert len(msgs) == 2
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    expected = "The AI model is temporarily unavailable. Please try again in a moment."
    assert plaintext == expected

    assert ws.frames_of_type("error")[0]["code"] == "llm_transient"

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.ERROR
    assert audit.response_summary == expected


@pytest.mark.asyncio
async def test_no_skills_persists_error_message(session_factory):
    """NoSkillsConfiguredError persists an error message; audit status == error."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    ws, audit_id = await _run_turn(
        session_factory, user, conv, _raises(NoSkillsConfiguredError("empty group"))
    )

    msgs = await _fetch_messages(session_factory, conv.id)
    assert len(msgs) == 2
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    # Only a skill run (invoked or pinned) raises it now — the
    # skill stopped being offered between the check and the run.
    assert "not available right now" in plaintext

    assert ws.frames_of_type("error")[0]["code"] == "no_skills"

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.ERROR
    assert audit.response_summary == plaintext


@pytest.mark.asyncio
async def test_skill_not_invocable_persists_error_message(session_factory):
    """An invoked skill no live-selected persona offers ends
    the turn with ``skill_not_invocable``; the message is persisted and the
    audit row is an error."""
    from backend.agents.supervisor import SkillNotInvocableError
    from backend.constants import SKILL_NOT_INVOCABLE_DETAIL

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    ws, audit_id = await _run_turn(
        session_factory, user, conv, _raises(SkillNotInvocableError("not offered"))
    )

    msgs = await _fetch_messages(session_factory, conv.id)
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    assert plaintext == SKILL_NOT_INVOCABLE_DETAIL
    # The prompt's frames carry its turn id — here the audit
    # id, since this frame sent no client_turn_id.
    assert ws.frames_of_type("error") == [
        {
            "type": "error",
            "code": "skill_not_invocable",
            "detail": SKILL_NOT_INVOCABLE_DETAIL,
            "turn_id": str(audit_id),
            # An access refusal is not retryable; no write ran;
            # the stored prompt's id rides along.
            "retryable": False,
            "wrote_tools": [],
            "skills_changed": False,
            "workspace_daemons_restarted": False,
            "user_message_id": str(msgs[0].id),
        }
    ]
    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.ERROR


@pytest.mark.asyncio
async def test_oauth_transient_persists_error_message(session_factory):
    """OAuthTransientError persists the exception text; audit status == error."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    ws, audit_id = await _run_turn(
        session_factory, user, conv, _raises(OAuthTransientError("token refresh failed"))
    )

    msgs = await _fetch_messages(session_factory, conv.id)
    assert len(msgs) == 2
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    assert plaintext == "token refresh failed"

    assert ws.frames_of_type("error")[0]["code"] == "oauth_transient_error"

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.ERROR
    assert audit.response_summary == "token refresh failed"


@pytest.mark.asyncio
async def test_oauth_consent_error_persists_when_server_missing(session_factory):
    """OAuthConsentRequired with an unknown server id falls to the consent-error branch
    and persists an error message (the 'OAuth server not found' path — its own,
    non-retryable code `oauth_server_not_found`)."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    # mcp_server_id that does not exist → db.get(McpServer, ...) returns None →
    # error branch persists "OAuth server not found".
    exc = OAuthConsentRequired(
        mcp_server_id=uuid.uuid4(), mcp_server_name="ghost", reason="initial"
    )
    ws, audit_id = await _run_turn(session_factory, user, conv, _raises(exc))

    msgs = await _fetch_messages(session_factory, conv.id)
    assert len(msgs) == 2
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    assert plaintext == "OAuth server not found"

    assert ws.frames_of_type("error")[0]["code"] == "oauth_server_not_found"
    assert ws.frames_of_type("error")[0]["retryable"] is False

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.ERROR
    assert audit.response_summary == "OAuth server not found"


# ===========================================================================
# Branches that must NOT persist an assistant message
# ===========================================================================


@pytest.mark.asyncio
async def test_needs_consent_persists_no_assistant_message(session_factory):
    """OAuthConsentRequired with a real server resolves via popup → no assistant row."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    # Build a real, OAuth-capable McpServer so begin_consent succeeds.
    from backend.db.models.configuration import McpServer
    from backend.db.models.tenant import TenantConfig

    async with session_factory() as s:
        server = McpServer(
            display_name=f"OAuth Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            enabled=True,
            auth_type="oauth",
            oauth_client_id="client-123",
            oauth_authorize_url="https://idp.example.com/authorize",
            oauth_scopes=["read"],
        )
        s.add(server)
        # public_url is required by begin_consent (get_public_url).
        cfg = (await s.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(
                tenant_name="Test Tenant",
                app_display_name="Test App",
                public_url="https://collhive.example.com",
            )
            s.add(cfg)
        else:
            cfg.public_url = "https://collhive.example.com"
        await s.commit()
        await s.refresh(server)

    exc = OAuthConsentRequired(
        mcp_server_id=server.id, mcp_server_name=server.display_name, reason="initial"
    )
    ws, audit_id = await _run_turn(session_factory, user, conv, _raises(exc))

    # needs_consent frame, no error frame.
    assert ws.frames_of_type("needs_consent"), "expected a needs_consent frame"
    assert not ws.frames_of_type("error")

    msgs = await _fetch_messages(session_factory, conv.id)
    # only the user message persists — no assistant row.
    assert [m.role for m in msgs] == ["user"]


@pytest.mark.asyncio
async def test_needs_credential_persists_no_assistant_message(session_factory):
    """CredentialRequired resolves via the credential form → no assistant row.

    Mirrors test_needs_consent_persists_no_assistant_message above —
    CredentialRequired is the per-user static-credential analogue of
    OAuthConsentRequired, and chat.py's handler for it persists nothing
    either (the credential form, not a popup, is what resolves the turn).
    """
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    exc = CredentialRequired(
        mcp_server_id=uuid.uuid4(), mcp_server_name="Acme API", credential_scheme="basic"
    )
    ws, audit_id = await _run_turn(session_factory, user, conv, _raises(exc))

    needs_credential_frames = ws.frames_of_type("needs_credential")
    assert needs_credential_frames, "expected a needs_credential frame"
    frame = needs_credential_frames[0]
    assert frame["mcp_server_id"] == str(exc.mcp_server_id)
    assert frame["mcp_server_name"] == "Acme API"
    assert frame["credential_scheme"] == "basic"
    assert not ws.frames_of_type("error")

    msgs = await _fetch_messages(session_factory, conv.id)
    # only the user message persists — no assistant row.
    assert [m.role for m in msgs] == ["user"]


# A viewer going away no longer ends a turn, so the old "mid-turn
# WebSocketDisconnect persists no assistant message" case is gone - see
# test_detached_turns.py for the answer that is saved with no socket.


# ===========================================================================
# Happy paths — unchanged behaviour (regression guards)
# ===========================================================================


@pytest.mark.asyncio
async def test_success_persists_response_and_audit_success(session_factory):
    """A successful turn persists the real response; audit status == success."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    result = SupervisorResult(response="Here is your answer", persona_name="finance")
    ws, audit_id = await _run_turn(session_factory, user, conv, _returns(result))

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    assert plaintext == "Here is your answer"
    assert msgs[1].audit_event_id == audit_id

    assert ws.frames_of_type("response")[0]["content"] == "Here is your answer"
    assert not ws.frames_of_type("error")

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.SUCCESS
    assert audit.response_summary == "Here is your answer"


@pytest.mark.asyncio
async def test_clarification_persists_question_and_audit_clarification(session_factory):
    """A clarification turn persists the question; audit status == clarification_requested."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    result = SupervisorResult(
        response="Which account did you mean?",
        clarification_request="Which account did you mean?",
    )
    ws, audit_id = await _run_turn(session_factory, user, conv, _returns(result))

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    assert plaintext == "Which account did you mean?"

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.CLARIFICATION_REQUESTED


@pytest.mark.asyncio
async def test_errored_first_turn_does_not_trip_title_generation(session_factory):
    """An errored first turn yields message_count == 2 (user + error) — no spurious
    title-generation trigger beyond the documented count."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    await _run_turn(session_factory, user, conv, _raises(ValueError("boom")))

    async with session_factory() as s:
        reloaded = await s.get(Conversation, conv.id)
        assert reloaded.message_count == 2


# ===========================================================================
# Read API — is_error derivation + trace events on the failed message
# ===========================================================================


async def _get_conversation_detail(user, conversation_id):
    """Call the read-route handler directly.

    Takes no sessionmaker: the handler takes only the
    caller's id and delegates to the conversations service, which owns its own
    session. The rows this reads are genuinely committed by `session_factory`,
    so that fresh session sees them.
    """
    from backend.api.conversations import get_conversation

    return await get_conversation(conversation_id, user.id)


async def _seed_trace_event(maker, audit_event_id, sequence, event_type):
    async with maker() as s:
        s.add(
            AgentTraceEvent(
                audit_event_id=audit_event_id,
                sequence=sequence,
                event_type=event_type.value,
                actor="supervisor",
                payload={},
            )
        )
        await s.commit()


@pytest.mark.asyncio
async def test_read_api_is_error_true_for_error_status(session_factory):
    """MessageOut.is_error is True for a message whose audit status is error."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    await _run_turn(session_factory, user, conv, _raises(ValueError("boom")))

    detail = await _get_conversation_detail(user, conv.id)
    assistant = [m for m in detail.messages if m.role == "assistant"][0]
    assert assistant.is_error is True
    assert assistant.content == "An internal error occurred"


@pytest.mark.asyncio
async def test_read_api_is_error_true_for_rbac_denied_status(session_factory):
    """MessageOut.is_error is True for a message whose audit status is rbac_denied.

    Pins the rbac-denied-reload-styling follow-up: the read API must treat
    rbac_denied as an error so the bubble renders error-styled on reload.
    """
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    await _run_turn(session_factory, user, conv, _raises(RBACDeniedError("nope")))

    detail = await _get_conversation_detail(user, conv.id)
    assistant = [m for m in detail.messages if m.role == "assistant"][0]
    assert assistant.is_error is True
    assert assistant.content == "Access denied"


@pytest.mark.asyncio
async def test_read_api_is_error_false_for_success(session_factory):
    """MessageOut.is_error is False for a successful turn."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    result = SupervisorResult(response="All good", persona_name="finance")
    await _run_turn(session_factory, user, conv, _returns(result))

    detail = await _get_conversation_detail(user, conv.id)
    assistant = [m for m in detail.messages if m.role == "assistant"][0]
    assert assistant.is_error is False


@pytest.mark.asyncio
async def test_read_api_is_error_false_for_clarification(session_factory):
    """MessageOut.is_error is False for a clarification turn (is_clarification True)."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    result = SupervisorResult(response="Which one?", clarification_request="Which one?")
    await _run_turn(session_factory, user, conv, _returns(result))

    detail = await _get_conversation_detail(user, conv.id)
    assistant = [m for m in detail.messages if m.role == "assistant"][0]
    assert assistant.is_error is False
    assert assistant.is_clarification is True


@pytest.mark.asyncio
async def test_read_api_failed_message_carries_pre_failure_trace_events(session_factory):
    """Trace events that fired before the failure come back on the failed message,
    sourced via audit_event_id (same path as a successful turn)."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    # run_impl writes two trace events against the turn's audit id, then raises.
    async def _impl(**kwargs):
        aid = kwargs["audit_event_id"]
        await _seed_trace_event(session_factory, aid, 1, TraceEventType.RBAC_CHECK)
        await _seed_trace_event(session_factory, aid, 2, TraceEventType.GROUP_ROUTED)
        raise ValueError("boom after routing")

    ws, audit_id = await _run_turn(session_factory, user, conv, _impl)

    detail = await _get_conversation_detail(user, conv.id)
    assistant = [m for m in detail.messages if m.role == "assistant"][0]
    assert assistant.is_error is True
    event_types = [e.event_type for e in assistant.trace_events]
    assert event_types == [
        TraceEventType.RBAC_CHECK.value,
        TraceEventType.GROUP_ROUTED.value,
        # The turn's error code, recorded last with the attempt.
        TraceEventType.TURN_ERROR.value,
    ]
    assert assistant.trace_events[-1].payload == {"code": "internal_error"}


# ===========================================================================
# The `consult` frame streams regardless of
# detailed-view mode; the `trace_event` frame for the SAME event stays gated
# ===========================================================================


async def _set_detailed_view_mode(maker: async_sessionmaker, mode: str) -> None:
    from backend.db.models.tenant import TenantConfig

    async with maker() as s:
        cfg = (await s.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(
                tenant_name="Test Tenant",
                app_display_name="Test App",
                public_url="https://collhive.example.com",
                detailed_view_mode=mode,
            )
            s.add(cfg)
        else:
            cfg.detailed_view_mode = mode
        await s.commit()


@pytest.mark.asyncio
async def test_consult_frame_streams_under_locked_off_but_trace_event_does_not(session_factory):
    """Two
    dedicated WS frames are sent REGARDLESS of detailed-view mode —
    `consult` for every `persona_consulted` event (the handoff divider)
    and `routed` for every `group_routed` event (the persona pill) —
    because both are normal-view elements, not detailed-view ones. Every
    OTHER trace event type stays fully gated: under `locked_off` (and the
    client not asking for it), NO `trace_event` frame is EVER sent for the
    turn, and — the security-relevant half of this test — nothing
    those other event types carry (a skill name, an LLM response body)
    reaches the wire in ANY frame, dedicated or not. Widening the
    `elif`/`if` in `_send_trace_frame` to cover every event type (rather
    than exactly `persona_consulted`/`group_routed`) would be caught here —
    by the frame-count/type assertions first, and by the payload-content
    assertions below for any leak that preserves counts."""
    from backend.telemetry.writer import write_trace_event

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _set_detailed_view_mode(session_factory, "locked_off")

    persona_id = uuid.uuid4()
    skill_id = uuid.uuid4()
    sensitive_skill_name = "R2-SENSITIVE-SKILL-NAME-MUST-NOT-LEAK"
    sensitive_llm_response = "R2-SENSITIVE-LLM-RESPONSE-BODY-MUST-NOT-LEAK"

    async def _impl(**kwargs):
        aid = kwargs["audit_event_id"]
        write_trace_event(
            aid,
            0,
            TraceEventType.GROUP_ROUTED,
            "supervisor",
            {
                "persona_id": str(persona_id),
                "persona_name": "Sales Ops",
                "persona_icon_url": None,
                "skill_id": str(skill_id),
            },
        )
        write_trace_event(
            aid,
            1,
            TraceEventType.SKILL_SELECTED,
            "subagent",
            {"skill_name": sensitive_skill_name},
        )
        write_trace_event(
            aid,
            2,
            TraceEventType.LLM_RESPONSE_PAYLOAD,
            "subagent",
            {
                "agent_purpose": "answer_directly",
                "model_name": "test-model",
                "actor": "subagent",
                "response": sensitive_llm_response,
                "usage": {},
                "messages": [],
            },
        )
        write_trace_event(
            aid,
            3,
            TraceEventType.PERSONA_CONSULTED,
            "subagent",
            {
                "target_persona_name": "Finance",
                "target_persona_id": str(persona_id),
                "target_skill_id": str(skill_id),
                "status": "started",
                "tool_calls": 0,
            },
        )
        write_trace_event(
            aid,
            4,
            TraceEventType.PERSONA_CONSULTED,
            "subagent",
            {
                "target_persona_name": "Finance",
                "target_persona_id": str(persona_id),
                "target_skill_id": str(skill_id),
                "status": "success",
                "tool_calls": 2,
            },
        )
        return SupervisorResult(response="Consulted Finance and got an answer.")

    ws, audit_id = await _run_turn(session_factory, user, conv, _impl)

    consult_frames = ws.frames_of_type("consult")
    assert [f["status"] for f in consult_frames] == ["started", "success"]
    assert consult_frames[1]["target_persona_name"] == "Finance"
    assert consult_frames[1]["target_persona_id"] == str(persona_id)
    assert consult_frames[1]["target_skill_id"] == str(skill_id)
    assert consult_frames[1]["tool_calls"] == 2

    # The routed frame is un-gated too — the
    # pill's data source.
    routed_frames = ws.frames_of_type("routed")
    assert len(routed_frames) == 1
    assert routed_frames[0]["persona_name"] == "Sales Ops"
    assert routed_frames[0]["persona_id"] == str(persona_id)
    # Persona display fields only — no skill id/name.
    assert set(routed_frames[0]) == {"type", "persona_id", "persona_name", "persona_icon_url"}

    # No trace_event frame of ANY kind streamed — locked_off gates the whole
    # ordinary trace channel, exactly as it did before this fix.
    assert ws.frames_of_type("trace_event") == []

    # The only frame TYPES ever sent for this
    # turn are the two dedicated, always-on ones plus the turn's own final
    # answer — never a bare trace_event, and never any frame at all for
    # skill_selected/llm_response_payload.
    assert {f["type"] for f in ws.sent} == {"consult", "routed", "response"}

    # Neither the skill name nor the LLM
    # response body appears in ANY frame sent over the wire — the security
    # property this test exists to pin, not just "no trace_event frame".
    import json

    wire_text = json.dumps(ws.sent)
    assert sensitive_skill_name not in wire_text
    assert sensitive_llm_response not in wire_text


@pytest.mark.asyncio
async def test_consult_frame_and_trace_event_both_stream_under_detailed_view(session_factory):
    """Sanity companion to the locked_off test above: with detailed view ON
    (`locked_on` — guarantees streaming regardless of the client's own
    request, mirroring `_should_stream`'s own semantics), the SAME
    `persona_consulted` event produces BOTH the dedicated `consult` frame
    and its `trace_event` twin — the fix adds a frame, it doesn't remove
    one."""
    from backend.telemetry.writer import write_trace_event

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _set_detailed_view_mode(session_factory, "locked_on")

    persona_id = uuid.uuid4()
    skill_id = uuid.uuid4()

    async def _impl(**kwargs):
        aid = kwargs["audit_event_id"]
        write_trace_event(
            aid,
            0,
            TraceEventType.PERSONA_CONSULTED,
            "subagent",
            {
                "target_persona_name": "Finance",
                "target_persona_id": str(persona_id),
                "target_skill_id": str(skill_id),
                "status": "success",
                "tool_calls": 1,
            },
        )
        return SupervisorResult(response="Consulted Finance and got an answer.")

    ws, audit_id = await _run_turn(session_factory, user, conv, _impl)

    assert len(ws.frames_of_type("consult")) == 1
    trace_events = ws.frames_of_type("trace_event")
    assert any(f["event_type"] == "persona_consulted" for f in trace_events)


@pytest.mark.asyncio
async def test_guard_real_persona_refusal_fires_without_the_opt_out(session_factory):
    """Guard for the module-wide `persona_selection_held_live` opt-out.

    This file's conversations carry no persona. With the real
    `selection_state` put back (i.e. the fixture's patch undone), the very
    same `_run_turn` path is refused before anything is stored and the
    Supervisor never runs — so the opt-out is what keeps the rest of this
    file green, not a silently broken refusal.
    """
    from backend.services._conversations_personas import selection_state as real_selection_state

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    supervisor_calls: list[dict] = []

    async def _impl(**kwargs):
        supervisor_calls.append(kwargs)
        return SupervisorResult(response="should never be produced")

    with patch("backend.api.chat.selection_state", real_selection_state):
        ws, _ = await _run_turn(session_factory, user, conv, _impl)

    errors = ws.frames_of_type("error")
    assert [e["code"] for e in errors] == ["persona_required"]
    assert errors[0]["detail"] == PERSONA_REQUIRED_NEVER_SELECTED_DETAIL
    assert supervisor_calls == []
    assert await _fetch_messages(session_factory, conv.id) == []


@pytest.mark.asyncio
async def test_profile_denied_is_a_clean_refusal_naming_no_skill_or_tool(session_factory):
    """A tool refused by the user's own security
    profile ends the turn with the ``profile_denied`` frame and the
    ``PROFILE_DENIED_DETAIL`` copy — audited as ``rbac_denied`` (it is an
    ``RBACDeniedError``) with the skill and persona on the admin-only row,
    and neither the skill nor the tool name in anything sent to the user."""
    from backend.agents.exceptions import ProfileDeniedError
    from backend.constants import PROFILE_DENIED_DETAIL

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    ws, audit_id = await _run_turn(
        session_factory,
        user,
        conv,
        _raises(
            ProfileDeniedError(
                "Security profile 'Contractors' denies tool 'delete_all' of skill 'secret-skill'",
                profile_name="Contractors",
                persona_name="finance",
                skill_name="secret-skill",
            )
        ),
    )
    error_frames = ws.frames_of_type("error")
    assert error_frames[0]["code"] == "profile_denied"
    assert error_frames[0]["detail"] == PROFILE_DENIED_DETAIL
    assert "secret-skill" not in str(ws.sent)
    assert "delete_all" not in str(ws.sent)

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit.status == AuditStatus.RBAC_DENIED
    assert audit.response_summary == PROFILE_DENIED_DETAIL
    assert audit.skill_group == "finance"
    assert audit.skill_name == "secret-skill"

    msgs = await _fetch_messages(session_factory, conv.id)
    async with session_factory() as s:
        plaintext = await decrypt_message_content(s, msgs[1].content, user.id)
    assert plaintext == PROFILE_DENIED_DETAIL


@pytest.mark.asyncio
async def test_turn_frame_skill_id_reaches_the_supervisor_and_a_bad_one_is_refused(
    session_factory,
):
    """The WS turn's optional ``skill_id`` (the `/` picker's
    invocation, one turn) is handed to ``Supervisor.run``; an unparseable
    one is refused with ``invalid_input`` before anything is persisted or
    dispatched."""
    from backend.api import chat as chat_module

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    seen: list = []

    async def _impl(**kwargs):
        seen.append(kwargs.get("skill_id"))
        return SupervisorResult(response="ok", persona_name="P")

    skill_id = uuid.uuid4()
    for raw, expect_call in ((str(skill_id), True), ("not-a-uuid", False)):
        ws = FakeWebSocket()
        async with session_factory() as db:
            with _patched_supervisor(_impl):
                await chat_module._process_turn(
                    ws,
                    user,
                    db,
                    {"message": "hi", "conversation_id": str(conv.id), "skill_id": raw},
                )
        await _drain_background_tasks()
        if expect_call:
            assert ws.frames_of_type("error") == []
        else:
            assert ws.frames_of_type("error") == [
                {
                    "type": "error",
                    "code": "invalid_input",
                    "detail": "Invalid skill_id",
                    # Refused before anything was stored.
                    "retryable": False,
                    "wrote_tools": [],
                    "skills_changed": False,
                    "workspace_daemons_restarted": False,
                    "user_message_id": None,
                }
            ]
    assert seen == [skill_id]
