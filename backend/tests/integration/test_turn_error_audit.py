"""A chat turn that ends in an error still writes its audit row.

`backend/api/chat.py::_process_turn` rolls back the turn's session on every
error path before persisting the error reply. In production the ``User`` the
turn holds was loaded by ``_auth`` on that SAME session, so the rollback
expires it — and the error path then read ``user.id`` for the audit write,
which lazy-loads on an async session (``MissingGreenlet``), escaped the
handler, and surfaced as "Unhandled exception in turn handler" with no audit
row for the failed turn.

`test_failed_turn_persistence.py` could not see this: it hands `_process_turn`
a ``User`` loaded in a different session, which the rollback never touches.
These tests drive the real WebSocket entry point (`_handle_chat`) instead, so
the per-turn ``_auth`` binds the user to the turn's session exactly as in
production. Only the Supervisor is faked — it raises the mid-turn error after
the turn has already written (the user message) to the database.
"""

import asyncio
import logging
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi import WebSocketDisconnect
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.llm import LLMTransientError
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
)
from backend.db.models.conversations import Conversation, Message
from backend.db.models.governance import AuditEvent
from backend.mcp_client.client import McpCallError
from backend.tests.fixtures.waits import idle

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("persona_selection_held_live"),
    pytest.mark.default_own_automation_persona,
]

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DEV_TOKEN = "dev"


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class ScriptedWebSocket:
    """A WebSocket that delivers one turn frame, then disconnects once the turn is done.

    The second ``receive_json`` waits for the turn task the FrameRouter
    launched (and one more loop pass, so its done-callback — the thing that
    logs "Unhandled exception in turn handler" — has run) before raising
    ``WebSocketDisconnect``; otherwise the router's teardown would cancel the
    turn mid-flight and the test would observe nothing.
    """

    def __init__(self, frame: dict) -> None:
        self._frames = [frame]
        self.sent: list[dict] = []
        self.cookies: dict[str, str] = {}

    async def accept(self) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        return None

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def receive_json(self) -> dict:
        if self._frames:
            return self._frames.pop(0)
        me = asyncio.current_task()
        turns = [
            t
            for t in asyncio.all_tasks()
            if t is not me and "_turn_handler" in t.get_coro().__qualname__
        ]
        if turns:
            await asyncio.wait(turns)
        # An employee chat turn is a task of the turn runner.
        from backend.turns import get_turn_runner

        await idle(get_turn_runner())
        from backend.tests.fixtures.chat_queue import drain_chat

        await drain_chat(me)
        for _ in range(3):
            await asyncio.sleep(0)
        raise WebSocketDisconnect(code=1000)

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


async def _dev_admin_conversation(maker: async_sessionmaker) -> tuple[uuid.UUID, uuid.UUID]:
    """Seed the dev admin (the identity the dev token authenticates as) and a conversation."""
    from backend.auth.dev import get_or_create_dev_admin

    async with maker() as db:
        user = await get_or_create_dev_admin(db)
        conv = Conversation(user_id=user.id)
        db.add(conv)
        await db.commit()
        return user.id, conv.id


async def _drain_background_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (McpCallError("upstream 502", status_code=502), "tool_error"),
        (LLMTransientError("provider overloaded", status_code=529, attempts=2), "llm_transient"),
        (
            # Every model of the list ran out of output room.
            LLMTransientError("limit", status_code=None, attempts=2, error_kind="output_limit"),
            "model_output_limit",
        ),
        (
            # Every model of the list exhausted its output retries.
            LLMTransientError("retries", status_code=None, attempts=2, error_kind="output_retries"),
            "model_output_retries",
        ),
        (RuntimeError("mock ran out of scripted responses"), "internal_error"),
    ],
    ids=["mcp_call_failure", "llm_transient", "output_limit", "output_retries", "model_error"],
)
async def test_errored_turn_writes_its_audit_row_without_an_unhandled_exception(
    session_factory, monkeypatch, caplog, exc, code
):
    from backend.api import chat as chat_module

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    caplog.set_level(logging.INFO)

    user_id, conv_id = await _dev_admin_conversation(session_factory)
    captured: dict = {}

    async def _run(**kwargs):
        captured["audit_event_id"] = kwargs["audit_event_id"]
        # A mid-turn write on the turn's own session, as the real Supervisor
        # makes before a tool or model call fails. It opens a transaction, so
        # the error path's rollback genuinely rolls something back — and, as
        # every SQLAlchemy rollback does, expires every instance the session
        # holds, the authenticated ``User`` included. (Raising with no
        # transaction open would make that rollback a no-op and hide the bug.)
        await kwargs["db"].execute(
            update(Conversation)
            .where(Conversation.id == kwargs["conversation_id"])
            .values(pinned=True)
        )
        raise exc

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run)
    ws = ScriptedWebSocket({"message": "hello", "conversation_id": str(conv_id)})

    with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
        await chat_module._handle_chat(ws, DEV_TOKEN, None)
    await _drain_background_tasks()

    # The user got the specific error frame, and only that one — no generic
    # "unexpected error" frame from the router's crash handler.
    errors = ws.frames_of_type("error")
    assert [f["code"] for f in errors] == [code], ws.sent
    if code == "model_output_limit":  # the exact employee text, ↻ Retry offered
        assert errors[0]["detail"] == "The model ran out of room before it could answer. Try again."
        assert errors[0]["retryable"] is True

    if code == "model_output_retries":  # fixed generic text, ↻ Retry offered
        assert errors[0]["detail"] == "The model did not give a usable answer. Try again."
        assert errors[0]["retryable"] is True
        # The per-run engine WARNING is this kind's one measured line: no
        # generic "LLM transient error after retry" line on top of it.
        assert not [r for r in caplog.records if "LLM transient error" in r.getMessage()]
    elif code == "llm_transient":
        assert [r for r in caplog.records if "LLM transient error after retry" in r.getMessage()]

    unhandled = [r for r in caplog.records if "Unhandled exception in turn handler" in r.message]
    assert unhandled == []
    audit_failures = [r for r in caplog.records if "Failed to write audit event" in r.message]
    assert audit_failures == []

    audit_id = captured["audit_event_id"]
    async with session_factory() as db:
        row = (
            await db.execute(select(AuditEvent).where(AuditEvent.id == audit_id))
        ).scalar_one_or_none()
        assert row is not None, "failed turn's audit row was never written"
        assert row.status == AuditStatus.ERROR
        assert row.user_id == user_id
        assert row.conversation_id == conv_id
        assert row.response_summary == errors[0]["detail"]

        # The error reply is persisted too, linked to the audit row.
        msgs = (
            (
                await db.execute(
                    select(Message)
                    .where(Message.conversation_id == conv_id)
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )
        assert [m.role for m in msgs] == ["user", "assistant"]
        assert msgs[1].audit_event_id == audit_id
        conv = await db.get(Conversation, conv_id)
        assert conv is not None and conv.pinned is False  # the mid-turn write was rolled back


# ---------------------------------------------------------------------------
# The automation runner's ai_step: same pattern, same fix
# ---------------------------------------------------------------------------


async def test_ai_step_that_rolls_back_mid_dispatch_still_audits_and_reraises(session_factory):
    """`runner.py::_execute_ai_step` wrote its audit row in a `finally` that read
    `automation.id` off the ORM row the graph runner handed it — bound to the
    run's session. A dispatch that rolls that session back before raising (the
    OAuth token refresh in `backend/identity/tokens.py` does exactly this on a
    transient IdP failure or an invalid grant) expired the row, so the
    `finally` raised `MissingGreenlet`: the audit row was lost AND the
    original exception — the one the graph runner routes on (re-consent,
    transient retry) — was replaced by it.
    """
    from backend.automations import runner as runner_module
    from backend.db.constants import AiStepSource, AutomationRunStatus, AutomationTrigger
    from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
    from backend.db.models.identity import User
    from backend.identity.tokens import OAuthTransientError

    async with session_factory() as setup:
        user = User(
            email=f"owner-{uuid.uuid4()}@test.com",
            display_name="Owner",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        setup.add(user)
        await setup.flush()
        automation = Automation(user_id=user.id, display_name="E2E digest")
        setup.add(automation)
        await setup.flush()
        instance = AutomationInstance(blueprint_id=automation.id, user_id=user.id)
        conv = Conversation(user_id=user.id)
        setup.add_all([instance, conv])
        await setup.flush()
        run = AutomationRun(
            instance_id=instance.id,
            trigger=AutomationTrigger.MANUAL,
            status=AutomationRunStatus.RUNNING,
        )
        setup.add(run)
        await setup.commit()
        ids = (user.id, automation.id, instance.id, conv.id, run.id)
    owner_id, automation_id, instance_id, conv_id, run_id = ids

    captured: dict = {}

    async def _dispatch(*, db, owner_id, audit_event_id, persona_id, prompt):
        captured["audit_event_id"] = audit_event_id
        await db.execute(update(Conversation).where(Conversation.id == conv_id).values(pinned=True))
        await db.rollback()  # as tokens.py's _refresh_with_lock does
        raise OAuthTransientError("IdP returned 503")

    async with session_factory() as db:
        live_automation = await db.get(Automation, automation_id)
        live_conv = await db.get(Conversation, conv_id)
        with (
            patch.object(runner_module, "run_free_prompt_step", _dispatch),
            pytest.raises(OAuthTransientError),
        ):
            await runner_module._execute_ai_step(
                db,
                automation=live_automation,
                automation_instance_id=instance_id,
                owner_id=owner_id,
                user_role_name="user",
                conversation=live_conv,
                ceiling="read_only",
                prompt="summarise",
                automation_run_id=run_id,
                trigger=AutomationTrigger.MANUAL,
                source=AiStepSource.FREE_PROMPT,
                source_skill_id=None,
            )
    await _drain_background_tasks()

    async with session_factory() as db:
        row = (
            await db.execute(select(AuditEvent).where(AuditEvent.id == captured["audit_event_id"]))
        ).scalar_one_or_none()
        assert row is not None, "the failed ai_step's audit row was never written"
        assert row.status == AuditStatus.ERROR
        assert row.automation_id == automation_id
        assert row.automation_instance_id == instance_id
        assert row.user_id == owner_id


# ---------------------------------------------------------------------------
# Error paths that do NOT reload the conversation
# ---------------------------------------------------------------------------
#
# The cases above all set `error_detail`, so the error block reloads the
# conversation (`load_conversation_owned_by`) before the audit write — which
# repopulates the expired row in the identity map and would hide a stray read
# of `conversation.id`. The paths below persist no error reply, so nothing
# reloads anything: the consent begin and the audit write must run purely off
# the scalars captured before the rollback (`actor.id`, `conv_id`). The fake
# Supervisor rolls the turn's session back itself, as `backend/identity/
# tokens.py` does before raising `OAuthConsentRequired`.


async def _rolls_back_then_raises(kwargs: dict, exc: BaseException) -> None:
    db = kwargs["db"]
    await db.execute(
        update(Conversation).where(Conversation.id == kwargs["conversation_id"]).values(pinned=True)
    )
    await db.rollback()
    raise exc


async def _oauth_server_with_public_url(maker: async_sessionmaker):
    """An OAuth MCP server `begin_consent` can build an authorize URL for."""
    from backend.db.models.configuration import McpServer
    from backend.db.models.tenant import TenantConfig

    async with maker() as db:
        cfg = (await db.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            db.add(
                TenantConfig(
                    tenant_name="Test Tenant",
                    app_display_name="Test App",
                    public_url="https://collhive.example.com",
                )
            )
        else:
            cfg.public_url = "https://collhive.example.com"
        server = McpServer(
            display_name=f"OAuth Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="oauth",
            oauth_client_id="client-123",
            oauth_authorize_url="https://idp.example.com/authorize",
            oauth_token_url="https://idp.example.com/token",
            oauth_scopes=["read"],
        )
        db.add(server)
        await db.commit()
        return server.id, server.display_name


async def _audit_row(maker: async_sessionmaker, audit_id: uuid.UUID) -> AuditEvent | None:
    async with maker() as db:
        return (
            await db.execute(select(AuditEvent).where(AuditEvent.id == audit_id))
        ).scalar_one_or_none()


async def test_consent_required_after_a_rollback_begins_consent_and_audits(
    session_factory, monkeypatch, caplog
):
    """A revoked refresh token: `tokens.py` rolls the turn's session back and
    raises `OAuthConsentRequired`. `begin_consent` must take the user's id,
    not the (now expired) user row — otherwise it raises `MissingGreenlet`,
    the handler's own `except` turns that into `oauth_consent_error`, and the
    user never gets the consent popup."""
    from backend.api import chat as chat_module
    from backend.db.models.oauth_consent import OauthConsentPending
    from backend.oauth.consent import OAuthConsentRequired

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    caplog.set_level(logging.INFO)

    user_id, conv_id = await _dev_admin_conversation(session_factory)
    server_id, server_name = await _oauth_server_with_public_url(session_factory)
    captured: dict = {}

    async def _run(**kwargs):
        captured["audit_event_id"] = kwargs["audit_event_id"]
        await _rolls_back_then_raises(
            kwargs, OAuthConsentRequired(server_id, server_name, reason="renewal")
        )

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run)
    ws = ScriptedWebSocket({"message": "hello", "conversation_id": str(conv_id)})

    with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
        await chat_module._handle_chat(ws, DEV_TOKEN, None)
    await _drain_background_tasks()

    assert ws.frames_of_type("error") == [], ws.sent
    consent = ws.frames_of_type("needs_consent")
    assert len(consent) == 1, ws.sent
    assert consent[0]["mcp_server_id"] == str(server_id)
    assert consent[0]["reason"] == "renewal"
    assert consent[0]["authorize_url"].startswith("https://idp.example.com/authorize?")

    for needle in (
        "begin_consent failed",
        "Unhandled exception in turn handler",
        "Failed to write audit event",
    ):
        assert [r for r in caplog.records if needle in r.message] == [], needle

    async with session_factory() as db:
        pending = (
            await db.execute(
                select(OauthConsentPending).where(
                    OauthConsentPending.state == uuid.UUID(consent[0]["state"])
                )
            )
        ).scalar_one()
        assert pending.user_id == user_id
        assert pending.mcp_server_id == server_id

    row = await _audit_row(session_factory, captured["audit_event_id"])
    assert row is not None, "the consent-required turn's audit row was never written"
    assert row.status == AuditStatus.ERROR
    assert row.user_id == user_id
    assert row.conversation_id == conv_id


@pytest.mark.parametrize("exc", [asyncio.CancelledError()], ids=["cancelled"])
async def test_turn_ended_by_cancellation_after_a_rollback_still_audits(
    session_factory, monkeypatch, caplog, exc
):
    """A turn the process cancels (shutdown; a client that drops no longer ends
    a turn) after the session was rolled back persists no reply -
    so nothing reloads the expired conversation, and the audit write must read
    `conv_id`, never `conversation.id`."""
    from backend.api import chat as chat_module

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    caplog.set_level(logging.INFO)

    user_id, conv_id = await _dev_admin_conversation(session_factory)
    captured: dict = {}

    async def _run(**kwargs):
        captured["audit_event_id"] = kwargs["audit_event_id"]
        await _rolls_back_then_raises(kwargs, exc)

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run)
    ws = ScriptedWebSocket({"message": "hello", "conversation_id": str(conv_id)})

    with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
        await chat_module._handle_chat(ws, DEV_TOKEN, None)
    await _drain_background_tasks()

    assert ws.frames_of_type("error") == [], ws.sent
    audit_failures = [r for r in caplog.records if "Failed to write audit event" in r.message]
    assert audit_failures == []

    row = await _audit_row(session_factory, captured["audit_event_id"])
    assert row is not None, "the interrupted turn's audit row was never written"
    assert row.status == AuditStatus.ERROR
    assert row.user_id == user_id
    assert row.conversation_id == conv_id


# ---------------------------------------------------------------------------
# A per-user credential refusal that ends the turn
# ---------------------------------------------------------------------------

_SECRET = "sk-super-secret-value-9f3c"  # noqa: S105 - test fixture, not a real credential
_GENERIC_TOOL_ERROR = (
    "The integration encountered an error and could not complete your request. "
    "If this continues, contact your administrator."
)


async def _run_turn_raising(session_factory, monkeypatch, caplog, raise_it):
    """Drive one real WebSocket turn whose Supervisor raises via *raise_it*;
    return the socket, the turn's audit id and every log line as a handler
    would format it (tracebacks included)."""
    from backend.api import chat as chat_module

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    caplog.set_level(logging.DEBUG)

    _user_id, conv_id = await _dev_admin_conversation(session_factory)
    captured: dict = {}

    async def _run(**kwargs):
        captured["audit_event_id"] = kwargs["audit_event_id"]
        raise_it()

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run)
    ws = ScriptedWebSocket({"message": "hello", "conversation_id": str(conv_id)})
    with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
        await chat_module._handle_chat(ws, DEV_TOKEN, None)
    await _drain_background_tasks()

    formatter = logging.Formatter("%(message)s")
    return ws, conv_id, captured["audit_event_id"], [formatter.format(r) for r in caplog.records]


@pytest.mark.parametrize("status_code", [401, 403])
async def test_credential_refused_turn_tells_the_employee_whose_credential(
    session_factory, monkeypatch, caplog, status_code
):
    from backend.services.mcp_credentials import CredentialRefused

    def raise_it():
        # What PersonaSubagent._dispatch_tool_call does for a refused call it
        # does not retry: the upstream error (whose body echoes the key) is
        # replaced, not chained.
        try:
            raise McpCallError(
                f"MCP server 'srv' returned {status_code}: invalid api key {_SECRET}",
                status_code=status_code,
            )
        except McpCallError:
            raise CredentialRefused("Static Server", "create_ticket", status_code) from None

    ws, conv_id, audit_id, logs = await _run_turn_raising(
        session_factory, monkeypatch, caplog, raise_it
    )

    errors = ws.frames_of_type("error")
    assert [f["code"] for f in errors] == ["tool_error"], ws.sent
    detail = errors[0]["detail"]
    expected = "Static Server refused create_ticket for your credential."
    if status_code == 401:
        expected += (
            " Your credential may be wrong or expired; you can replace it under "
            "Connected Integrations."
        )
    assert detail == expected
    # Standard view shows no HTTP status (ARCHITECTURE.md, tool errors).
    assert "HTTP" not in detail and str(status_code) not in detail
    for line in logs:
        assert _SECRET not in line, f"secret leaked into a log record: {line!r}"

    async with session_factory() as db:
        row = (
            await db.execute(select(AuditEvent).where(AuditEvent.id == audit_id))
        ).scalar_one_or_none()
        assert row is not None and row.status == AuditStatus.ERROR
        assert row.response_summary == detail
        msgs = (
            (
                await db.execute(
                    select(Message)
                    .where(Message.conversation_id == conv_id)
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )
        # The error reply is persisted, like the generic tool_error branch's.
        assert [m.role for m in msgs] == ["user", "assistant"]
        assert msgs[1].audit_event_id == audit_id


async def test_shared_key_403_turn_keeps_the_generic_tool_error(
    session_factory, monkeypatch, caplog
):
    def raise_it():
        raise McpCallError("MCP server 'srv' returned 403: forbidden", status_code=403)

    ws, _conv_id, _audit_id, _logs = await _run_turn_raising(
        session_factory, monkeypatch, caplog, raise_it
    )

    errors = ws.frames_of_type("error")
    assert [(f["code"], f["detail"]) for f in errors] == [("tool_error", _GENERIC_TOOL_ERROR)]
