"""Improve my prompt's records, against committed data (no transactional session): its own audit
row lands unpatched, marked in its INSERT, with usage and cost, holding no draft text; the later
turn's Retry, Resume and daemon notice are what they were with a row between; the conversation's
usage counts its tokens.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.schemas.model_settings import ModelListModelEntry as M
from backend.schemas.prompt_improvement import PromptImprovementRequest
from backend.services import model_settings as ms
from backend.services import prompt_improvement as svc
from backend.services.conversations import get_conversation_usage
from backend.telemetry.writer import drain_pending_writes
from backend.tests.integration.test_answer_check import ALL_BOXES, _Reviewer, _world
from backend.tests.integration.test_answer_check_records import (
    _eligibility,
    _insert_turn_error,
)
from backend.tests.integration.test_prompt_improvement import (
    DRAFT,
    REWRITE,
    SETTING,
    _Improver,
)

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
SECRET = "Tell the board about SECRETPROJECT"


@pytest_asyncio.fixture
async def maker():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _committed_world(maker):
    async with maker() as s:
        w = await _world(s, reviewer=_Reviewer("doubts"))
        await ms.persist(s, SETTING, await ms.validate(s, [M(model_id=w.check_model.id)]))
        await s.commit()
    w.improver = _Improver()
    return w


async def _improve(w, draft=SECRET):
    async def _resolve(model_id, _db):
        return w.improver.model

    with (
        patch("backend.services.prompt_improvement.resolve_model", side_effect=_resolve),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        out = await svc.improve_for_employee(
            w.actor,
            PromptImprovementRequest(
                draft=draft, persona_ids=[w.persona.id], conversation_id=w.conv.id
            ),
        )
    await drain_pending_writes()
    return out


async def _rows(maker, w):
    async with maker() as s:
        return list(
            (
                await s.execute(
                    select(AuditEvent).where(
                        AuditEvent.user_id == w.user.id, AuditEvent.prompt_improvement.is_(True)
                    )
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.asyncio
async def test_the_audit_row_lands_marked_with_usage_and_cost_and_no_text(maker):
    w = await _committed_world(maker)
    out = await _improve(w)
    assert out.rewrite == REWRITE
    (row,) = await _rows(maker, w)
    assert row.prompt_improvement is True and row.answer_check_message_id is None
    assert row.user_id == w.user.id and row.conversation_id == w.conv.id
    assert row.status == "success" and row.subagent_model_id == w.check_model.id
    assert row.token_usage["calls"][0]["agent_purpose"] == "prompt_improvement"
    assert row.token_usage["input_tokens"] > 0
    assert isinstance(row.cost_details, list) and len(row.cost_details) == 1
    assert row.arguments is None and row.response_summary is None
    assert row.skill_group is None and row.skill_name is None
    # Not a word of the draft or the rewrite anywhere the audit keeps: the row, its trace.
    async with maker() as s:
        traces = (
            (
                await s.execute(
                    select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == row.id)
                )
            )
            .scalars()
            .all()
        )
    dump = repr(row.__dict__) + repr([t.payload for t in traces])
    assert "SECRETPROJECT" not in dump and REWRITE not in dump and "Said which quarter" not in dump


@pytest.mark.asyncio
async def test_a_malformed_retry_leaves_no_output_in_its_real_trace_rows(maker):
    w = await _committed_world(maker)
    w.improver = _Improver({"changes": "LEAKY-OUTPUT"}, {"changes": [], "rewrite": REWRITE})
    await _improve(w)
    (row,) = await _rows(maker, w)
    async with maker() as s:
        traces = (
            (
                await s.execute(
                    select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == row.id)
                )
            )
            .scalars()
            .all()
        )
    types = [t.event_type for t in traces]
    assert "output_validation_retry" in types
    assert "LEAKY-OUTPUT" not in repr([t.payload for t in traces])


@pytest.mark.asyncio
async def test_the_conversations_usage_counts_its_tokens(maker):
    w = await _committed_world(maker)
    before = await get_conversation_usage(w.user.id, w.conv.id, ALL_BOXES)
    await _improve(w)
    (row,) = await _rows(maker, w)
    after = await get_conversation_usage(w.user.id, w.conv.id, ALL_BOXES)
    assert (after.input_tokens or 0) - (before.input_tokens or 0) == row.token_usage["input_tokens"]


@pytest.mark.asyncio
async def test_an_improvement_does_not_change_what_a_retry_of_the_prompt_sees(maker):
    w = await _committed_world(maker)
    await _insert_turn_error(maker, w, "invalid_input")
    before = await _eligibility(maker, w)
    assert not before.allowed
    await _improve(w)
    await _improve(w, DRAFT)
    assert await _eligibility(maker, w) == before


@pytest.mark.asyncio
async def test_an_improvement_does_not_hide_the_daemons_restarted_notice(maker):
    from datetime import timedelta

    from backend.db.constants import AuditStatus, TraceEventType
    from backend.db.models.conversations import Message
    from backend.services._conversations_persistence import latest_attempt_restarted_daemons

    w = await _committed_world(maker)
    async with maker() as s:
        stopped = AuditEvent(
            user_id=w.user.id,
            user_role="user",
            status=AuditStatus.ERROR,
            conversation_id=w.conv.id,
            timestamp=w.question.created_at + timedelta(milliseconds=5),
        )
        s.add(stopped)
        await s.flush()
        s.add(
            AgentTraceEvent(
                audit_event_id=stopped.id,
                sequence=1_000_000,
                event_type=TraceEventType.TURN_STOPPED.value,
                actor="chat",
                payload={"workspace_daemons_restarted": True},
            )
        )
        await s.commit()

    async def notice() -> bool:
        async with maker() as s:
            return await latest_attempt_restarted_daemons(
                s, w.conv.id, await s.get(Message, w.question.id)
            )

    assert await notice() is True
    await _improve(w)
    assert await notice() is True


@pytest.mark.asyncio
async def test_the_audit_log_lists_the_row_with_its_marker(maker):
    from backend.services.audit import get_audit_event

    w = await _committed_world(maker)
    await _improve(w)
    (row,) = await _rows(maker, w)
    event = await get_audit_event(row.id)
    assert event.prompt_improvement is True and event.answer_check_message_id is None
