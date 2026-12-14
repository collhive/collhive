"""The Admin Assistant's history: sized in tokens like
chat's instead of the last 20 messages, with the same per-attempt fit and
the same rolling summary, kept on its own conversation table - encrypted with
the admin's key, cursor moved by compare-and-set."""

from __future__ import annotations

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents._history import LoadedHistory, summary_block
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.providers.labels import ModelLabel, tag_model
from backend.services._admin_chat_persistence import get_or_create_admin_conversation
from backend.services.admin_chat import (
    load_history_for_llm,
    persist_assistant_message,
    persist_user_message,
)
from backend.services.conversation_summary import RollingSummary
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_admin_agent_tool_loop import (
    _make_admin_user,
    _make_provider_and_model,
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            await session.execute(
                text(
                    "INSERT INTO system_config (id, platform_version) VALUES (1, 't') "
                    "ON CONFLICT (id) DO UPDATE SET history_max_tokens = 16000, "
                    "summarise_older_messages = true, summary_max_tokens = 2000"
                )
            )
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


async def _seed(admin, n: int, size: int = 400) -> None:
    for i in range(n):
        body = f"{i:03d}".ljust(size, "x")
        await (persist_user_message if i % 2 == 0 else persist_assistant_message)(admin.id, body)


async def _cap(db, tokens: int) -> None:
    await db.execute(text("UPDATE system_config SET history_max_tokens = :t"), {"t": tokens})


@pytest.mark.asyncio
async def test_the_history_is_no_longer_cut_at_twenty_messages(db):
    admin = await _make_admin_user(db)
    await _seed(admin, 60, size=40)  # 10 tokens each: far under the cap
    history = await load_history_for_llm(admin.id)
    assert isinstance(history, LoadedHistory) and len(history) == 60
    assert history[0]["content"].startswith("000") and history[-1]["content"].startswith("059")
    assert history.sequences == list(range(60))  # the admin chat counts from 0


@pytest.mark.asyncio
async def test_the_history_is_bounded_by_the_token_cap_oldest_dropped(db):
    admin = await _make_admin_user(db)
    await _cap(db, 1000)
    await _seed(admin, 40)  # 100 tokens each
    history = await load_history_for_llm(admin.id)
    assert 5 <= len(history) <= 11
    assert history[-1]["content"].startswith("039")
    assert history.older_max_sequence == history.sequences[0] - 1
    assert history.summary is not None and history.summary.scope == "admin"


@pytest.mark.asyncio
async def test_the_switch_off_leaves_the_admin_history_without_a_summary(db):
    admin = await _make_admin_user(db)
    await db.execute(text("UPDATE system_config SET summarise_older_messages = false"))
    await _seed(admin, 4)
    history = await load_history_for_llm(admin.id)
    assert history.summary is None


def _handle(conv, admin, **kw) -> RollingSummary:
    return RollingSummary(
        scope="admin",
        conversation_id=conv.id,
        user_id=admin.id,
        text=kw.get("text"),
        through=kw.get("through"),
        marker=None,
        enabled=True,
        max_tokens=2000,
    )


@pytest.mark.asyncio
async def test_the_summary_is_stored_on_the_admin_conversation_encrypted_and_cas_guarded(db):
    admin = await _make_admin_user(db)
    await _seed(admin, 20)
    conv = await get_or_create_admin_conversation(db, admin.id)
    model = FunctionModel(
        lambda m, i: ModelResponse(parts=[TextPart("Admin summary: renamed the Finance persona")]),
        model_name="s",
    )
    tag_model(model, ModelLabel("S", "s", context_window=100_000))
    from backend.agents.backups import ResolvedModels

    winner, loser = _handle(conv, admin), _handle(conv, admin)
    winner.bind_answering(ResolvedModels(model, [], uuid.uuid4()))
    loser.bind_answering(ResolvedModels(model, [], uuid.uuid4()))
    kwargs = dict(
        call="admin_assistant",
        reactive=False,
        ratio=4.0,
        audit_event_id=uuid.uuid4(),
        seq=[0],
        actor="admin_agent",
        usage_out=None,
    )
    with (
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        assert await winner.update(upto_sequence=12, **kwargs) is True
        assert await loser.update(upto_sequence=6, **kwargs) is False
    row = (
        await db.execute(
            text(
                "SELECT rolling_summary, summary_through_sequence "
                "FROM admin_chat_conversations WHERE id = :c"
            ),
            {"c": conv.id},
        )
    ).one()
    assert row.summary_through_sequence == 11
    assert b"Finance" not in bytes(row.rolling_summary)
    assert loser.text == "Admin summary: renamed the Finance persona" and loser.through == 11
    reloaded = await load_history_for_llm(admin.id)
    assert reloaded.summary.text == "Admin summary: renamed the Finance persona"
    assert reloaded.summary.through == 11


@pytest.mark.asyncio
async def test_an_admin_turn_over_a_small_window_summarises_with_the_assistants_own_models(db):
    from backend.admin_agent.agent import AdminAgent

    admin = await _make_admin_user(db)
    model_row = await _make_provider_and_model(db)
    await set_system_models(db, "admin_agent", model_row.id)  # no "Conversation summary" list
    await _seed(admin, 40)
    history = await load_history_for_llm(admin.id)

    answers: list[list[str]] = []
    summary_prompts: list[str] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        first = next((p.content for p in messages[-1].parts if isinstance(p, UserPromptPart)), "")
        if isinstance(first, str) and first.startswith("Current summary:"):
            summary_prompts.append(first)
            return ModelResponse(parts=[TextPart("ADMIN-SUMMARY")])
        answers.append(
            [
                p.content
                for m in messages
                for p in m.parts
                if isinstance(p, UserPromptPart | TextPart)
            ]
        )
        return ModelResponse(parts=[TextPart("admin answer")])

    model = FunctionModel(fn, model_name="admin-model")
    tag_model(
        model, ModelLabel("Admin", "admin-model", context_window=2_000, max_output_tokens=100)
    )

    async def _resolve(model_id, _db):
        return model

    events: list[tuple] = []

    def trace(audit_event_id, sequence, event_type, actor, payload=None, *_):
        events.append((event_type, payload))

    with (
        patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve),
        patch("backend.providers.registry.resolve_model", side_effect=_resolve),
        patch("backend.agents.llm.write_trace_event", side_effect=trace),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
    ):
        result = await AdminAgent().run(
            prompt="the new admin question",
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor=admin,
            message_history=history,
        )
    assert result.text == "admin answer"
    assert summary_prompts
    assert answers[0][0] == summary_block("ADMIN-SUMMARY")
    kinds = [p["call"] for t, p in events if t == TraceEventType.HISTORY_FIT]
    assert kinds == ["admin_assistant"]
    (row,) = [p for t, p in events if t == TraceEventType.CONVERSATION_SUMMARISED]
    assert row["scope"] == "admin" and "ADMIN-SUMMARY" not in str(row)
