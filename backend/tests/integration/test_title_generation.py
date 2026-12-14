"""Integration tests for conversation title generation.

Tests the `generate_title` helper in `backend/services/_conversations_title_generator.py`
(moved from `backend/conversations/title_generator.py`).
All tests use real Postgres (collhive_test) with committed rows.

NOT duplicated here (already in test_llm_call_hygiene.py):
- run_agent_with_retry is called with agent_purpose='title_generation'
- Agent is constructed with the correct model_settings (TITLE_TEMPERATURE, TITLE_MAX_TOKENS)

Covers:
1. Happy path — title set, encrypted, decryptable with user's DEK
2. Already-titled conversation → LLM not called, title unchanged
3. title_generator_model_id unset → silent skip, title stays NULL
4. Wrong message shape: only 1 message → skip
5. Wrong message shape: first message is assistant (not user) → skip
6. Input truncation: >500-char messages → prompt contains truncated forms
7. Empty/whitespace title from LLM → no title written
8. LLM raises an exception → swallowed, no crash, title stays NULL
9. frame_sender provided → receives a title_updated frame on success
10. frame_sender not called when generation is skipped
11. frame_sender exception is swallowed; title still persists
12. No frame_sender (None default) → safe, title still persists
"""

import asyncio
import os
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.conversations import Conversation, Message
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.services._conversations_crypto import decrypt_message_content, encrypt_message_content
from backend.tests.fixtures.model_lists import set_system_models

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


async def _make_provider(maker: async_sessionmaker) -> LlmProvider:
    """Create and commit a real LlmProvider row; return the persisted object."""
    async with maker() as session:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://api.example.com",
        )
        session.add(provider)
        await session.commit()
        await session.refresh(provider)
        return provider


async def _make_model(maker: async_sessionmaker, provider_id: uuid.UUID) -> LlmModel:
    """Create and commit a real LlmModel row; return the persisted object."""
    async with maker() as session:
        model = LlmModel(
            provider_id=provider_id,
            model_identifier=f"model-{uuid.uuid4()}",
            display_name="Title Generator Test Model",
        )
        session.add(model)
        await session.commit()
        await session.refresh(model)
        return model


@pytest_asyncio.fixture
async def real_model_id(session_factory: async_sessionmaker) -> uuid.UUID:
    """Create a committed LlmProvider + LlmModel; return the model UUID.

    This is the ID to pass to _set_title_generator_model so the FK constraint
    on system_config.title_generator_model_id is satisfied.
    """
    provider = await _make_provider(session_factory)
    model = await _make_model(session_factory, provider.id)
    return model.id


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


async def _add_message(
    maker: async_sessionmaker,
    conversation_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
    content: str,
    sequence: int,
) -> Message:
    """Encrypt content and persist a Message row."""
    async with maker() as session:
        encrypted = await encrypt_message_content(session, content, user_id)
        msg = Message(
            conversation_id=conversation_id,
            sequence=sequence,
            role=role,
            content=encrypted,
        )
        session.add(msg)
        await session.commit()
        await session.refresh(msg)
        return msg


async def _get_conversation(maker: async_sessionmaker, conv_id: uuid.UUID) -> Conversation:
    async with maker() as session:
        return await session.get(Conversation, conv_id)


async def _set_title_generator_model(maker: async_sessionmaker, model_id: uuid.UUID) -> None:
    """Set system_config.title_generator_model_id (UPDATE the singleton row)."""
    async with maker() as session:
        cfg = (
            await session.execute(__import__("sqlalchemy").select(SystemConfig).limit(1))
        ).scalar_one_or_none()
        if cfg is not None:
            await set_system_models(session, "title_generator", model_id)
            await session.commit()


async def _clear_title_generator_model(maker: async_sessionmaker) -> None:
    """Set system_config.title_generator_model_id to NULL."""
    async with maker() as session:
        cfg = (
            await session.execute(__import__("sqlalchemy").select(SystemConfig).limit(1))
        ).scalar_one_or_none()
        if cfg is not None:
            await set_system_models(session, "title_generator")
            await session.commit()


# ---------------------------------------------------------------------------
# Shared patch helpers
# ---------------------------------------------------------------------------


def _patch_resolve_and_agent(llm_output: str):
    """Return a context-manager stack that patches resolve_model + Agent + run_agent_with_retry.

    The patched run_agent_with_retry returns a fake result whose .output is `llm_output`.
    Also captures the prompt passed to run_agent_with_retry.
    """
    captured_prompts: list[str] = []

    async def _fake_run(agent: Any, prompt: Any, **kwargs: Any) -> Any:
        captured_prompts.append(str(prompt))
        result = MagicMock()
        result.output = llm_output
        return result

    patches = [
        patch(
            "backend.services._conversations_title_generator.resolve_model",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("backend.services._conversations_title_generator.Agent", return_value=MagicMock()),
        patch(
            "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
            side_effect=_fake_run,
        ),
    ]
    return patches, captured_prompts


# ===========================================================================
# Test 1 — Happy path: title is set, encrypted, and decryptable
# ===========================================================================


@pytest.mark.asyncio
async def test_happy_path_title_set_and_decryptable(session_factory, real_model_id):
    """Happy path: with 2 valid messages and a configured model, title is written encrypted."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "What is the weather?", 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", "It is sunny today.", 2)

    # Point system_config at the real model row (FK-safe).
    await _set_title_generator_model(session_factory, real_model_id)

    patches, _ = _patch_resolve_and_agent("Weather Today")
    try:
        for p in patches:
            p.start()

        from backend.services._conversations_title_generator import generate_title

        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)
    finally:
        for p in reversed(patches):
            p.stop()

    # Reload from DB — title should be non-NULL bytes
    reloaded = await _get_conversation(session_factory, conv.id)
    assert reloaded.title is not None, "Title must be persisted"

    # Decrypt and assert plaintext
    async with session_factory() as db:
        plaintext = await decrypt_message_content(db, reloaded.title, user.id)
    assert plaintext == "Weather Today"


# ===========================================================================
# Test 2 — Already-titled conversation → LLM not called
# ===========================================================================


@pytest.mark.asyncio
async def test_skip_when_title_already_exists(session_factory, real_model_id):
    """Conversation with existing title → generate_title returns early; LLM not called."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "Hello", 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", "Hi there", 2)

    # Pre-set an encrypted title
    async with session_factory() as db:
        existing_title = await encrypt_message_content(db, "Old Title", user.id)
        c = await db.get(Conversation, conv.id)
        c.title = existing_title
        await db.commit()

    await _set_title_generator_model(session_factory, real_model_id)

    run_agent_mock = AsyncMock()
    with (
        patch(
            "backend.services._conversations_title_generator.resolve_model",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("backend.services._conversations_title_generator.Agent", return_value=MagicMock()),
        patch(
            "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
            new=run_agent_mock,
        ),
    ):
        from backend.services._conversations_title_generator import generate_title

        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)

    run_agent_mock.assert_not_called()

    # Title must be unchanged
    reloaded = await _get_conversation(session_factory, conv.id)
    async with session_factory() as db:
        plaintext = await decrypt_message_content(db, reloaded.title, user.id)
    assert plaintext == "Old Title"


# ===========================================================================
# Test 3 — title_generator_model_id unset → silent skip
# ===========================================================================


@pytest.mark.asyncio
async def test_skip_when_no_model_configured(session_factory):
    """When title_generator_model_id is NULL, generate_title returns silently; no crash."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "Hello", 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", "Hi", 2)

    await _clear_title_generator_model(session_factory)

    run_agent_mock = AsyncMock()
    with patch(
        "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
        new=run_agent_mock,
    ):
        from backend.services._conversations_title_generator import generate_title

        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)

    run_agent_mock.assert_not_called()

    reloaded = await _get_conversation(session_factory, conv.id)
    assert reloaded.title is None


# ===========================================================================
# Test 4 — Only 1 message → skip
# ===========================================================================


@pytest.mark.asyncio
async def test_skip_when_only_one_message(session_factory, real_model_id):
    """With only a single user message, generate_title returns early; title stays NULL."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "Hello", 1)

    await _set_title_generator_model(session_factory, real_model_id)

    run_agent_mock = AsyncMock()
    with (
        patch(
            "backend.services._conversations_title_generator.resolve_model",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("backend.services._conversations_title_generator.Agent", return_value=MagicMock()),
        patch(
            "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
            new=run_agent_mock,
        ),
    ):
        from backend.services._conversations_title_generator import generate_title

        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)

    run_agent_mock.assert_not_called()

    reloaded = await _get_conversation(session_factory, conv.id)
    assert reloaded.title is None


# ===========================================================================
# Test 5 — First message is assistant (wrong order) → skip
# ===========================================================================


@pytest.mark.asyncio
async def test_skip_when_first_message_not_user(session_factory, real_model_id):
    """When first message is assistant (unexpected order), generate_title skips."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    # sequence 1 = assistant, sequence 2 = user  (wrong order)
    await _add_message(session_factory, conv.id, user.id, "assistant", "I go first?", 1)
    await _add_message(session_factory, conv.id, user.id, "user", "Weird", 2)

    await _set_title_generator_model(session_factory, real_model_id)

    run_agent_mock = AsyncMock()
    with (
        patch(
            "backend.services._conversations_title_generator.resolve_model",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("backend.services._conversations_title_generator.Agent", return_value=MagicMock()),
        patch(
            "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
            new=run_agent_mock,
        ),
    ):
        from backend.services._conversations_title_generator import generate_title

        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)

    run_agent_mock.assert_not_called()

    reloaded = await _get_conversation(session_factory, conv.id)
    assert reloaded.title is None


# ===========================================================================
# Test 6 — Input truncation: >500-char content → prompt has truncated forms
# ===========================================================================


@pytest.mark.asyncio
async def test_input_truncated_to_500_chars_in_prompt(session_factory, real_model_id):
    """Messages longer than 500 chars are truncated to 500 in the LLM prompt."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    long_user = "U" * 600
    long_assistant = "A" * 700

    await _add_message(session_factory, conv.id, user.id, "user", long_user, 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", long_assistant, 2)

    await _set_title_generator_model(session_factory, real_model_id)

    captured_prompts: list[str] = []

    async def _capture_run(agent: Any, prompt: Any, **kwargs: Any) -> Any:
        captured_prompts.append(str(prompt))
        result = MagicMock()
        result.output = "Long Topic"
        return result

    with (
        patch(
            "backend.services._conversations_title_generator.resolve_model",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("backend.services._conversations_title_generator.Agent", return_value=MagicMock()),
        patch(
            "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
            side_effect=_capture_run,
        ),
    ):
        from backend.services._conversations_title_generator import generate_title

        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)

    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    # The truncated user text (500 U's) appears; the original 600 does not
    assert "U" * 500 in prompt
    assert "U" * 501 not in prompt
    # The truncated assistant text (500 A's) appears; the original 700 does not
    assert "A" * 500 in prompt
    assert "A" * 501 not in prompt


# ===========================================================================
# Test 7 — Empty/whitespace title from LLM → no title written
# ===========================================================================


@pytest.mark.asyncio
async def test_empty_llm_output_does_not_set_title(session_factory, real_model_id):
    """When the LLM returns an empty string, conv.title stays NULL."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "Hello", 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", "Hi", 2)

    await _set_title_generator_model(session_factory, real_model_id)

    patches, _ = _patch_resolve_and_agent("")  # LLM returns empty string
    try:
        for p in patches:
            p.start()

        from backend.services._conversations_title_generator import generate_title

        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)
    finally:
        for p in reversed(patches):
            p.stop()

    reloaded = await _get_conversation(session_factory, conv.id)
    assert reloaded.title is None


# ===========================================================================
# Test 8 — LLM raises → swallowed, no crash, title stays NULL
# ===========================================================================


@pytest.mark.asyncio
async def test_llm_failure_is_swallowed(session_factory, real_model_id):
    """When run_agent_with_retry raises, generate_title swallows it; no exception propagates."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "Hello", 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", "Hi", 2)

    await _set_title_generator_model(session_factory, real_model_id)

    async def _raise(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("LLM exploded")

    with (
        patch(
            "backend.services._conversations_title_generator.resolve_model",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("backend.services._conversations_title_generator.Agent", return_value=MagicMock()),
        patch(
            "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
            side_effect=_raise,
        ),
    ):
        from backend.services._conversations_title_generator import generate_title

        # Must NOT raise
        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)

    reloaded = await _get_conversation(session_factory, conv.id)
    assert reloaded.title is None


# ===========================================================================
# Test 9 — frame_sender receives title_updated frame
# ===========================================================================


@pytest.mark.asyncio
async def test_frame_sender_receives_title_updated(session_factory, real_model_id):
    """When frame_sender is provided, it is called with the correct title_updated payload."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "What is AI?", 1)
    await _add_message(
        session_factory, conv.id, user.id, "assistant", "AI is artificial intelligence.", 2
    )

    await _set_title_generator_model(session_factory, real_model_id)

    patches, _ = _patch_resolve_and_agent("What Is AI")
    received_frames: list[dict] = []

    async def _frame_sender(frame: dict) -> None:
        received_frames.append(frame)

    try:
        for p in patches:
            p.start()

        from backend.services._conversations_title_generator import generate_title

        async with session_factory() as db:
            await generate_title(db, conv.id, user.id, frame_sender=_frame_sender)
    finally:
        for p in reversed(patches):
            p.stop()

    assert len(received_frames) == 1
    frame = received_frames[0]
    assert frame["type"] == "title_updated"
    assert frame["conversation_id"] == str(conv.id)
    assert frame["title"] == "What Is AI"


@pytest.mark.asyncio
async def test_generated_title_is_published_to_the_owners_user_channel(
    session_factory, real_model_id
):
    """Besides the sending socket's ``title_updated``, the
    owner's other tabs get ``conversation_title_updated`` on the user channel."""
    from backend.turns import InProcessTurnRunner, set_turn_runner

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "What is AI?", 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", "AI is it.", 2)
    await _set_title_generator_model(session_factory, real_model_id)

    class Tab:
        def __init__(self) -> None:
            self.frames: list[dict] = []

        async def send(self, frame: dict) -> None:
            self.frames.append(frame)

    runner = InProcessTurnRunner(2)
    set_turn_runner(runner)
    tab, stranger = Tab(), Tab()
    await runner.subscribe_user(user.id, tab)
    await runner.subscribe_user(uuid.uuid4(), stranger)
    patches, _ = _patch_resolve_and_agent("What Is AI")
    try:
        for p in patches:
            p.start()

        from backend.services._conversations_title_generator import generate_title

        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)
        for _ in range(5):
            await asyncio.sleep(0.01)
    finally:
        for p in reversed(patches):
            p.stop()
        await runner.shutdown(0.1)
        set_turn_runner(None)

    assert tab.frames == [
        {
            "type": "conversation_title_updated",
            "conversation_id": str(conv.id),
            "title": "What Is AI",
        }
    ]
    assert stranger.frames == []


# ===========================================================================
# Test 10 — frame_sender NOT called when generation is skipped (no model)
# ===========================================================================


@pytest.mark.asyncio
async def test_frame_sender_not_called_when_skipped(session_factory):
    """frame_sender must not be invoked when title generation is skipped."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "Hi", 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", "Hello", 2)

    # Ensure no model configured so generation skips
    await _clear_title_generator_model(session_factory)

    frame_sender_mock = AsyncMock()

    from backend.services._conversations_title_generator import generate_title

    async with session_factory() as db:
        await generate_title(db, conv.id, user.id, frame_sender=frame_sender_mock)

    frame_sender_mock.assert_not_called()


# ===========================================================================
# Test 11 — frame_sender exception swallowed; title still persists
# ===========================================================================


@pytest.mark.asyncio
async def test_frame_sender_exception_swallowed_title_persists(session_factory, real_model_id):
    """If frame_sender raises, the exception is swallowed and the title is already persisted."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "Tell me about cats.", 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", "Cats are great!", 2)

    await _set_title_generator_model(session_factory, real_model_id)

    patches, _ = _patch_resolve_and_agent("Cats Are Great")

    async def _failing_sender(frame: dict) -> None:
        raise RuntimeError("WebSocket closed")

    try:
        for p in patches:
            p.start()

        from backend.services._conversations_title_generator import generate_title

        # Must NOT raise
        async with session_factory() as db:
            await generate_title(db, conv.id, user.id, frame_sender=_failing_sender)
    finally:
        for p in reversed(patches):
            p.stop()

    # Title must be persisted despite frame_sender failure
    reloaded = await _get_conversation(session_factory, conv.id)
    assert reloaded.title is not None

    async with session_factory() as db:
        plaintext = await decrypt_message_content(db, reloaded.title, user.id)
    assert plaintext == "Cats Are Great"


# ===========================================================================
# Test 12 — No frame_sender (None) → safe, title persists
# ===========================================================================


@pytest.mark.asyncio
async def test_no_frame_sender_is_safe(session_factory, real_model_id):
    """Calling generate_title without frame_sender (default None) persists title safely."""
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    await _add_message(session_factory, conv.id, user.id, "user", "Explain Python.", 1)
    await _add_message(session_factory, conv.id, user.id, "assistant", "Python is a language.", 2)

    await _set_title_generator_model(session_factory, real_model_id)

    patches, _ = _patch_resolve_and_agent("Python Explained")
    try:
        for p in patches:
            p.start()

        from backend.services._conversations_title_generator import generate_title

        # frame_sender omitted entirely
        async with session_factory() as db:
            await generate_title(db, conv.id, user.id)
    finally:
        for p in reversed(patches):
            p.stop()

    reloaded = await _get_conversation(session_factory, conv.id)
    assert reloaded.title is not None

    async with session_factory() as db:
        plaintext = await decrypt_message_content(db, reloaded.title, user.id)
    assert plaintext == "Python Explained"
