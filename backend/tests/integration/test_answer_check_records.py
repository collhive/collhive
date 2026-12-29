"""The Answer check's records, against committed data (no transactional session): its own audit
row lands unpatched with usage and cost and counts in the conversation's usage; a conversation
delete and a user delete remove the verdict; a user with audit history cannot be deleted, so a
verdict never outlives its owner.

There is no export of a user's data that covers messages, so there is no verdict to include in one.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import MessageAnswerCheck
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.services import admin_users
from backend.services import answer_checks as svc
from backend.services.conversations import delete_conversation, get_conversation_usage
from backend.services.errors import ConflictError
from backend.telemetry.writer import drain_pending_writes
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_answer_check import ALL_BOXES, _Reviewer, _world
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def maker():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _committed_world(maker):
    async with maker() as s:
        w = await _world(s, reviewer=_Reviewer("doubts"))
        await s.commit()
    return w


async def _run_check(w):
    async def _resolve(model_id, _db):
        return w.reviewer.model

    with (
        patch("backend.services.answer_checks.resolve_model", side_effect=_resolve),
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        out = await svc.check_answer(w.actor, w.conv.id, w.answer.id, ALL_BOXES)
    await drain_pending_writes()
    return out


async def _check_row(maker, message_id):
    async with maker() as s:
        return await s.get(MessageAnswerCheck, message_id)


@pytest.mark.asyncio
async def test_the_audit_row_lands_with_usage_and_cost_and_counts_in_the_conversation(maker):
    w = await _committed_world(maker)
    out = await _run_check(w)
    assert out.state == "done"
    async with maker() as s:
        rows = (
            (await s.execute(select(AuditEvent).where(AuditEvent.conversation_id == w.conv.id)))
            .scalars()
            .all()
        )
        # The conversation's own world has one more audit row (the answer's); the check's is
        # the one named by the stored check.
        stored = await s.get(MessageAnswerCheck, w.answer.id)
        (row,) = [r for r in rows if r.id == stored.audit_event_id]
        assert row.user_id == w.user.id and row.conversation_id == w.conv.id
        assert row.answer_check_message_id == w.answer.id
        assert row.skill_group is None and row.skill_name is None
        assert row.status == "success"
        assert row.token_usage["calls"][0]["agent_purpose"] == "answer_check"
        assert row.token_usage["input_tokens"] > 0
        assert isinstance(row.cost_details, list) and len(row.cost_details) == 1
    # The conversation's usage totals read the check's snapshot.
    usage = await get_conversation_usage(w.user.id, w.conv.id, ALL_BOXES)
    assert sum(m.calls for m in usage.models) >= 1
    assert (usage.input_tokens or 0) >= row.token_usage["input_tokens"]


@pytest.mark.asyncio
async def test_deleting_the_conversation_removes_the_verdict(maker):
    w = await _committed_world(maker)
    await _run_check(w)
    assert await _check_row(maker, w.answer.id) is not None
    await delete_conversation(w.user.id, w.conv.id)
    assert await _check_row(maker, w.answer.id) is None


@pytest.mark.asyncio
async def test_a_user_with_a_check_has_audit_history_and_cannot_be_deleted(maker):
    w = await _committed_world(maker)
    await _run_check(w)
    async with maker() as s:
        admin = make_actor(await make_user(s, is_admin=True))
        await s.commit()
    with pytest.raises(ConflictError):
        await admin_users.delete_user(admin, w.user.id)
    # Nothing was removed.
    assert await _check_row(maker, w.answer.id) is not None


@pytest.mark.asyncio
async def test_deleting_a_user_removes_their_checks(maker):
    """A claim with no audit history (a check that never reached its model call) goes with
    the user through the ordinary delete."""
    w = await _committed_world(maker)
    async with maker() as s:
        # The world's own answer audit row would block the delete: a user with only a claim.
        from sqlalchemy import delete, update

        from backend.db.models.conversations import Message

        await s.execute(
            update(Message).where(Message.conversation_id == w.conv.id).values(audit_event_id=None)
        )
        await s.execute(delete(AuditEvent).where(AuditEvent.user_id == w.user.id))
        assert await svc._claim(s, w.answer.id, w.user.id) is not None
        admin = make_actor(await make_user(s, is_admin=True))
        await s.commit()
    assert await _check_row(maker, w.answer.id) is not None
    await admin_users.delete_user(admin, w.user.id)
    assert await _check_row(maker, w.answer.id) is None
    async with maker() as s:
        assert await s.get(User, w.user.id) is None


# -- the check's audit row is nobody's attempt ------------------------------------------


async def _insert_turn_error(maker, w, code: str):
    """A failed attempt of the world's prompt: an audit row with a non-retryable ``turn_error``,
    and the failed reply that goes with it."""
    from datetime import timedelta

    from backend.db.constants import AuditStatus, TraceEventType
    from backend.db.models.governance import AgentTraceEvent
    from backend.tests.integration.test_answer_check import _message

    async with maker() as s:
        failed = AuditEvent(
            user_id=w.user.id,
            user_role="user",
            status=AuditStatus.ERROR,
            conversation_id=w.conv.id,
            timestamp=w.question.created_at + timedelta(milliseconds=5),
        )
        s.add(failed)
        await s.flush()
        s.add(
            AgentTraceEvent(
                audit_event_id=failed.id,
                sequence=1_000_000,
                event_type=TraceEventType.TURN_ERROR.value,
                actor="chat",
                payload={"code": code},
            )
        )
        await _message(
            s, w.conv, 3, "assistant", "Something went wrong",
            audit_event_id=failed.id, chain_step=1, chain_persona_id=w.persona.id,
        )  # fmt: skip
        await s.commit()
    return failed


async def _eligibility(maker, w):
    from backend.db.models.conversations import Message
    from backend.services._conversations_persistence import retry_eligibility

    async with maker() as s:
        question = await s.get(Message, w.question.id)
        return await retry_eligibility(s, w.conv.id, question)


@pytest.mark.asyncio
async def test_a_check_does_not_change_what_a_retry_of_the_prompt_sees(maker):
    """A chained turn whose second step failed non-retryably, with step 1 checked: the retry
    decision (allowed, reason, skill, last error, can_resume, writes) is exactly what it was."""
    w = await _committed_world(maker)
    await _insert_turn_error(maker, w, "invalid_input")
    before = await _eligibility(maker, w)
    assert not before.allowed
    await _run_check(w)
    after = await _eligibility(maker, w)
    assert after == before


@pytest.mark.asyncio
async def test_a_check_keeps_the_skill_a_retry_re_sends_and_the_resume_offer(maker):
    from backend.db.constants import TraceEventType
    from backend.db.models.conversations import Message
    from backend.db.models.governance import AgentTraceEvent

    w = await _committed_world(maker)
    skill_id = __import__("uuid").uuid4()
    async with maker() as s:
        ev = (
            await s.execute(
                select(AgentTraceEvent).where(
                    AgentTraceEvent.audit_event_id == w.audit.id,
                    AgentTraceEvent.event_type == TraceEventType.GROUP_ROUTED.value,
                )
            )
        ).scalar_one()
        ev.payload = {**ev.payload, "reason": "skill_invoked", "skill_id": str(skill_id)}
        (await s.get(Message, w.answer.id)).cut_off = True
        await s.commit()
    before = await _eligibility(maker, w)
    assert before.skill_id == skill_id
    await _run_check(w)
    after = await _eligibility(maker, w)
    assert after.skill_id == skill_id
    assert after == before  # allowed, can_resume, wrote_tools, last_error_code all unchanged


@pytest.mark.asyncio
async def test_a_check_does_not_hide_the_daemons_restarted_notice(maker):
    from datetime import timedelta

    from backend.db.constants import AuditStatus, TraceEventType
    from backend.db.models.conversations import Message
    from backend.db.models.governance import AgentTraceEvent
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
    await _run_check(w)
    assert await notice() is True


@pytest.mark.asyncio
async def test_the_check_row_is_marked_in_its_insert_and_left_out_of_the_statistics(maker):
    from datetime import UTC, datetime, timedelta

    from backend.schemas.audit_stats import StatMetric, StatsQuery
    from backend.services.audit import get_audit_event, query_audit_stats

    w = await _committed_world(maker)
    await _run_check(w)
    async with maker() as s:
        checked = (await s.get(MessageAnswerCheck, w.answer.id)).audit_event_id
    event = await get_audit_event(checked)
    assert event.answer_check_message_id == w.answer.id  # the audit log still lists it, marked
    now = datetime.now(UTC)
    result = await query_audit_stats(
        StatsQuery(
            metric=StatMetric.COUNT,
            time_range={"start": now - timedelta(hours=1), "end": now + timedelta(hours=1)},
        )
    )
    # Every row of this user: the world's own answer row counts, the check's does not. (Other
    # committed rows of the file may exist, so compare against the rows of this conversation.)
    async with maker() as s:
        mine = (
            (await s.execute(select(AuditEvent.id).where(AuditEvent.conversation_id == w.conv.id)))
            .scalars()
            .all()
        )
    assert len(mine) == 2  # the answer's row and the check's
    total_before = result.rows[0][0]
    assert total_before >= 1
    # Removing the check from the count is exact: the same query over only this user.
    from backend.schemas.audit_stats import StatDimension, StatsFilter

    only_user = await query_audit_stats(
        StatsQuery(
            metric=StatMetric.COUNT,
            filters=[StatsFilter(field=StatDimension.USER, op="eq", value=str(w.user.id))],
            time_range={"start": now - timedelta(hours=1), "end": now + timedelta(hours=1)},
        )
    )
    assert only_user.rows == [[1]]
