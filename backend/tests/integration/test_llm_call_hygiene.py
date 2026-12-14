"""Integration tests for LLM call hygiene — admin history and usage→audit.

Tests:
1. load_admin_history_for_llm — returns last N messages in ascending order,
   decrypted, skips undecryptable rows without raising.
2. History excludes the just-persisted current user message (loaded BEFORE
   persist, so the new message is NOT included).
3. AdminAgent.run() forwards message_history to run_agent_with_retry:
   - non-empty when prior turns exist.
   - absent/None on a fresh conversation.
4. Usage→audit integration: a successful chat turn writes a NON-NULL
   audit_tool_calls.token_usage with the expected shape.

Schema note: admin_chat_messages.content is LargeBinary — encrypted via pgcrypto
using the same encrypt_message_content / decrypt_message_content helpers that
production code uses.  Tests that seed messages use the helpers directly so the
decryption in load_admin_history_for_llm can succeed.

Sessions: tests that exercise paths with their own internal commits (admin agent
endpoint, write_audit_event) use committed sessions (not transactional); the
schema is wiped by applied_migrations at session start so committed rows are fine.
"""

import asyncio
import os
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
)
from backend.db.models.admin_chat import AdminChatMessage
from backend.db.models.conversations import Conversation
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.services._admin_chat_persistence import (
    get_or_create_admin_conversation,
    load_admin_history_for_llm,
    persist_admin_assistant_message,
    persist_admin_user_message,
)
from backend.services._conversations_crypto import encrypt_message_content
from backend.tests.fixtures.model_lists import set_system_models

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    """Yield a fresh-engine async_sessionmaker; dispose the engine on teardown."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Committed fixture builders
# ---------------------------------------------------------------------------


async def _make_user(maker: async_sessionmaker) -> User:
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Admin User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _drain_background_tasks() -> None:
    """Let fire-and-forget audit/trace writer tasks complete."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ===========================================================================
# Part 1: load_admin_history_for_llm
# ===========================================================================


@pytest.mark.asyncio
async def test_load_admin_history_returns_messages_in_ascending_order(session_factory):
    """load_admin_history_for_llm returns messages in ascending sequence order."""
    user = await _make_user(session_factory)

    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)
        # Seed three messages in order: user, assistant, user
        await persist_admin_user_message(db, conv, "first user message")
        await persist_admin_assistant_message(db, conv, "first assistant reply")
        await persist_admin_user_message(db, conv, "second user message")

    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)
        history = await load_admin_history_for_llm(db, conv, user.id)

    assert len(history) == 3
    assert history[0]["role"] == "user"
    assert history[0]["content"] == "first user message"
    assert history[1]["role"] == "assistant"
    assert history[1]["content"] == "first assistant reply"
    assert history[2]["role"] == "user"
    assert history[2]["content"] == "second user message"


@pytest.mark.asyncio
async def test_load_admin_history_is_sized_by_tokens_not_a_message_count(session_factory):
    """load_admin_history_for_llm is no longer cut at the last 20 messages: it reads newest first up
    to `system_config.history_max_tokens` (default 16000 tokens), so 25 short messages all come
    back, oldest first."""
    user = await _make_user(session_factory)

    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)
        for i in range(25):
            if i % 2 == 0:
                await persist_admin_user_message(db, conv, f"user msg {i}")
            else:
                await persist_admin_assistant_message(db, conv, f"assistant msg {i}")

    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)
        history = await load_admin_history_for_llm(db, conv, user.id)

    assert len(history) == 25
    assert [entry["content"] for entry in history][:2] == ["user msg 0", "assistant msg 1"]
    assert history[-1]["content"] == "user msg 24"
    for entry in history:
        assert isinstance(entry["role"], str)
        assert isinstance(entry["content"], str)


@pytest.mark.asyncio
async def test_load_admin_history_skips_undecryptable_rows(session_factory):
    """load_admin_history_for_llm skips rows that cannot be decrypted, without raising."""
    user = await _make_user(session_factory)
    other_user_id = uuid.uuid4()  # different user → wrong DEK → decryption fails

    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)

        # Seed one good message encrypted for the real user
        good_encrypted = await encrypt_message_content(db, "good message", user.id)

        # Seed one bad message encrypted for a DIFFERENT user (wrong DEK)
        bad_encrypted = await encrypt_message_content(db, "bad message", other_user_id)

        # Insert good message at sequence 0
        db.add(
            AdminChatMessage(
                conversation_id=conv.id,
                sequence=0,
                role="user",
                content=good_encrypted,
            )
        )
        # Insert bad message at sequence 1
        db.add(
            AdminChatMessage(
                conversation_id=conv.id,
                sequence=1,
                role="assistant",
                content=bad_encrypted,
            )
        )
        await db.commit()

    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)
        history = await load_admin_history_for_llm(db, conv, user.id)

    # Only the decryptable row should survive
    assert len(history) == 1
    assert history[0]["content"] == "good message"


@pytest.mark.asyncio
async def test_load_admin_history_empty_for_fresh_conversation(session_factory):
    """load_admin_history_for_llm returns [] for a conversation with no messages."""
    user = await _make_user(session_factory)

    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)
        history = await load_admin_history_for_llm(db, conv, user.id)

    assert history == []


# ===========================================================================
# Part 1 (ordering): history excludes the just-persisted current message
# ===========================================================================


@pytest.mark.asyncio
async def test_history_loaded_before_persist_excludes_current_message(session_factory):
    """History is loaded BEFORE the current user message is persisted.

    This mirrors the `_event_stream` flow:
      1. load_admin_history_for_llm (captures N prior turns)
      2. persist_admin_user_message (persists the NEW message)
    The new message must NOT appear in the history that was captured at step 1.
    """
    user = await _make_user(session_factory)

    # Seed one prior turn (user + assistant)
    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)
        await persist_admin_user_message(db, conv, "previous question")
        await persist_admin_assistant_message(db, conv, "previous answer")

    # Now simulate the _event_stream ordering: load THEN persist
    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)
        # Step 1 — load history (2 messages so far)
        history_before = await load_admin_history_for_llm(db, conv, user.id)
        # Step 2 — persist the current user message
        await persist_admin_user_message(db, conv, "current question")
        # Load again to verify it was added (control check)
        history_after = await load_admin_history_for_llm(db, conv, user.id)

    # The loaded-before history must NOT contain "current question"
    contents_before = [h["content"] for h in history_before]
    assert "current question" not in contents_before
    assert "previous question" in contents_before
    assert "previous answer" in contents_before

    # The loaded-after history DOES contain "current question"
    contents_after = [h["content"] for h in history_after]
    assert "current question" in contents_after


# ===========================================================================
# Part 1 (API integration): AdminAgent.run() forwards message_history
# ===========================================================================


@pytest.mark.asyncio
async def test_admin_agent_run_passes_history_when_prior_turns_exist(session_factory):
    """AdminAgent.run() passes a non-empty message_history to run_agent_with_retry
    when the conversation has prior turns."""
    user = await _make_user(session_factory)
    from backend.db.models.platform import SystemConfig
    from backend.db.models.providers import LlmModel, LlmProvider

    # Seed a provider + model + system_config so AdminAgent can boot
    async with session_factory() as db:
        provider = LlmProvider(
            kind="openai_compatible", name=f"prov-{uuid.uuid4()}", base_url="https://example.com"
        )
        db.add(provider)
        await db.flush()
        model = LlmModel(
            provider_id=provider.id,
            model_identifier="test-model",
            display_name="Test Model",
        )
        db.add(model)
        await db.flush()
        config = await db.get(SystemConfig, 1)
        if config is None:
            config = SystemConfig(id=1, platform_version="0.0.0")
            db.add(config)
        await db.flush()
        await set_system_models(db, "admin_agent", model.id)
        await db.commit()

    # Seed prior turns in the admin conversation
    async with session_factory() as db:
        conv = await get_or_create_admin_conversation(db, user.id)
        await persist_admin_user_message(db, conv, "tell me about roles")
        await persist_admin_assistant_message(db, conv, "here are the roles")

    # Now call AdminAgent.run() with a fresh session; patch run_agent_with_retry
    captured_history_kwargs: list[Any] = []

    async def _fake_run(agent: Any, prompt: Any, **kwargs: Any) -> Any:
        captured_history_kwargs.append(kwargs.get("history_fit"))
        # The tool loop's output_type is plain str (see agent.py _run_with_tools) —
        # AdminAgentResponse is built by the caller from result.output + audit_ctx.actions.
        fake_response = MagicMock()
        fake_response.output = "done"
        return fake_response

    async with session_factory() as db:
        with (
            patch(
                "backend.admin_agent.agent.resolve_model", new=AsyncMock(return_value=MagicMock())
            ),
            patch("backend.admin_agent.agent.run_agent_with_retry_fallback", side_effect=_fake_run),
            patch("backend.admin_agent.agent.Agent", return_value=MagicMock()),
        ):
            import backend.services._admin_chat_persistence as _persistence
            from backend.admin_agent.agent import AdminAgent

            agent = AdminAgent()
            # Replicate the _event_stream flow: load history BEFORE passing to run()
            conv = await _persistence.get_or_create_admin_conversation(db, user.id)
            loaded_history = await _persistence.load_admin_history_for_llm(db, conv, user.id)
            result = await agent.run(
                prompt="now do it for the other role",
                message_history=loaded_history or None,
                actor=user,
            )

    assert result.text == "done"
    assert len(captured_history_kwargs) == 1
    fit = captured_history_kwargs[0]
    # The history goes out as a per-attempt fit: the candidate is the
    # prior 2 turns, fitted to the model that is actually called.
    assert fit is not None and fit.kind == "admin_assistant"
    assert len(fit.candidate) == 2, "the candidate history should hold the prior turns"


@pytest.mark.asyncio
async def test_admin_agent_run_passes_no_history_on_fresh_conversation(session_factory):
    """AdminAgent.run() passes absent/None message_history on a fresh conversation."""
    user = await _make_user(session_factory)  # actor required by AdminAgent.run()
    from backend.db.models.platform import SystemConfig
    from backend.db.models.providers import LlmModel, LlmProvider

    async with session_factory() as db:
        provider = LlmProvider(
            kind="openai_compatible", name=f"prov-{uuid.uuid4()}", base_url="https://example.com"
        )
        db.add(provider)
        await db.flush()
        model = LlmModel(
            provider_id=provider.id,
            model_identifier="test-model",
            display_name="Test Model",
        )
        db.add(model)
        await db.flush()
        config = await db.get(SystemConfig, 1)
        if config is None:
            config = SystemConfig(id=1, platform_version="0.0.0")
            db.add(config)
        await db.flush()
        await set_system_models(db, "admin_agent", model.id)
        await db.commit()

    captured_history_kwargs: list[Any] = []

    async def _fake_run(agent: Any, prompt: Any, **kwargs: Any) -> Any:
        captured_history_kwargs.append(kwargs.get("history_fit"))
        # The tool loop's output_type is plain str (see agent.py _run_with_tools) —
        # AdminAgentResponse is built by the caller from result.output + audit_ctx.actions.
        fake_response = MagicMock()
        fake_response.output = "hello"
        return fake_response

    async with session_factory() as db:
        with (
            patch(
                "backend.admin_agent.agent.resolve_model", new=AsyncMock(return_value=MagicMock())
            ),
            patch("backend.admin_agent.agent.run_agent_with_retry_fallback", side_effect=_fake_run),
            patch("backend.admin_agent.agent.Agent", return_value=MagicMock()),
        ):
            from backend.admin_agent.agent import AdminAgent

            agent = AdminAgent()
            # Fresh conversation — no history
            result = await agent.run(prompt="hello", message_history=None, actor=user)

    assert result.text == "hello"
    assert len(captured_history_kwargs) == 1
    fit = captured_history_kwargs[0]
    # A fresh conversation has an empty candidate (the fit then sends message_history=[]).
    # The key invariant: the LLM is not polluted with stale history from prior sessions.
    assert fit is not None
    assert len(fit.candidate) == 0, "Fresh conversation should produce an empty candidate"


# ===========================================================================
# Part 2: usage→audit integration
# ===========================================================================


class FakeWebSocket:
    """Records every frame; ignores send after close."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


async def _make_committed_user(maker: async_sessionmaker) -> User:
    """Alias used by usage→audit tests."""
    return await _make_user(maker)


async def _fetch_audit(maker: async_sessionmaker, audit_event_id: uuid.UUID) -> AuditEvent | None:
    async with maker() as session:
        return (
            await session.execute(select(AuditEvent).where(AuditEvent.id == audit_event_id))
        ).scalar_one_or_none()


async def _make_conversation(maker: async_sessionmaker, user_id: uuid.UUID) -> Conversation:
    async with maker() as session:
        conv = Conversation(user_id=user_id)
        session.add(conv)
        await session.commit()
        await session.refresh(conv)
        return conv


def _patched_supervisor_with_usage(usage_dict: dict | None):
    """Patch backend.api.chat.Supervisor so .run() returns a SupervisorResult with usage set."""
    from backend.agents.supervisor import SupervisorResult

    result = SupervisorResult(
        response="Here is your answer",
        persona_name="finance",
        usage=usage_dict,
    )

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(return_value=result)
    mock_cls = MagicMock(return_value=mock_sup)
    return patch("backend.api.chat.Supervisor", mock_cls)


async def _run_chat_turn(
    maker: async_sessionmaker,
    user: User,
    conversation: Conversation,
    usage_dict: dict | None,
) -> tuple[FakeWebSocket, uuid.UUID]:
    """Drive _process_turn with a mocked Supervisor that returns a specific usage dict."""
    from backend.api import chat as chat_module

    ws = FakeWebSocket()
    captured: dict = {}

    async def _wrapped(**kwargs: Any) -> Any:
        captured["audit_event_id"] = kwargs.get("audit_event_id")
        from backend.agents.supervisor import SupervisorResult

        return SupervisorResult(
            response="Here is your answer",
            persona_name="finance",
            usage=usage_dict,
        )

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=_wrapped)
    mock_cls = MagicMock(return_value=mock_sup)

    async with maker() as db:
        conv = await db.get(Conversation, conversation.id)
        with patch("backend.api.chat.Supervisor", mock_cls):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": "give me some data", "conversation_id": str(conv.id)},
            )
    await _drain_background_tasks()
    return ws, captured.get("audit_event_id")


@pytest.mark.asyncio
async def test_successful_turn_writes_non_null_token_usage(session_factory):
    """A successful chat turn writes a NON-NULL audit_tool_calls.token_usage with correct shape."""
    user = await _make_committed_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    usage = {
        "input_tokens": 150,
        "output_tokens": 40,
        "requests": 3,
        "calls": [
            {"agent_purpose": "route", "input_tokens": 50, "output_tokens": 10, "requests": 1},
            {
                "agent_purpose": "select_skill",
                "input_tokens": 40,
                "output_tokens": 8,
                "requests": 1,
            },
            {
                "agent_purpose": "synthesise",
                "input_tokens": 60,
                "output_tokens": 22,
                "requests": 1,
            },
        ],
    }

    ws, audit_id = await _run_chat_turn(session_factory, user, conv, usage)

    assert ws.frames_of_type("response"), "should have a response frame"
    assert not ws.frames_of_type("error"), "should have no error frame"

    assert audit_id is not None
    audit = await _fetch_audit(session_factory, audit_id)
    assert audit is not None
    assert audit.status == AuditStatus.SUCCESS

    # token_usage must be persisted and non-NULL
    assert audit.token_usage is not None, "token_usage must not be NULL on a successful turn"
    tu = audit.token_usage
    assert tu["input_tokens"] == 150
    assert tu["output_tokens"] == 40
    assert tu["requests"] == 3
    assert "calls" in tu
    assert len(tu["calls"]) == 3


@pytest.mark.asyncio
async def test_failed_turn_writes_null_token_usage(session_factory):
    """A failed chat turn (supervisor error) writes NULL token_usage to audit_tool_calls."""
    user = await _make_committed_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    # Pass usage=None (no Supervisor result on error path)
    ws, audit_id = await _run_chat_turn(session_factory, user, conv, usage_dict=None)

    # We're passing a result (not raising), so the turn succeeds from chat.py's perspective.
    # This test verifies the NULL path when usage is None on the SupervisorResult.
    audit = await _fetch_audit(session_factory, audit_id)
    assert audit is not None
    assert audit.token_usage is None, "token_usage must be NULL when sup_result.usage is None"


@pytest.mark.asyncio
async def test_token_usage_shape_has_required_keys(session_factory):
    """token_usage dict has input_tokens, output_tokens, requests, and calls keys."""
    user = await _make_committed_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    usage = {
        "input_tokens": 10,
        "output_tokens": 5,
        "requests": 1,
        "calls": [
            {
                "agent_purpose": "route",
                "input_tokens": 10,
                "output_tokens": 5,
                "requests": 1,
            }
        ],
    }

    ws, audit_id = await _run_chat_turn(session_factory, user, conv, usage)
    audit = await _fetch_audit(session_factory, audit_id)

    assert audit is not None
    assert audit.token_usage is not None
    for key in ("input_tokens", "output_tokens", "requests", "calls"):
        assert key in audit.token_usage, f"token_usage missing key: {key}"
