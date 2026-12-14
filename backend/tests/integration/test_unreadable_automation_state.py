"""A damaged ``automation_run_states.writes`` must
not fail a delivery thread's reload or the Automations run list."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, update

from backend.agents.resume import ResumeStateError
from backend.db.models.automations import AutomationRunState
from backend.db.models.identity import User
from backend.services._automations_run_state import open_run_state, read_write_labels
from backend.services._conversations_crypto import encrypt_message_content
from backend.tests.integration.test_automation_run_retry_continue import (  # noqa: F401
    _failed_world,
    session_factory,
)

pytestmark = pytest.mark.default_own_automation_persona


async def _damage(maker, run_id, *columns: str) -> None:
    async with maker() as s:
        stranger = User(
            email=f"s-{uuid.uuid4()}@test.com",
            display_name="S",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(stranger)
        await s.flush()
        blob = await encrypt_message_content(s, "{}", stranger.id)
        await s.execute(
            update(AutomationRunState)
            .where(AutomationRunState.run_id == run_id)
            .values(**{c: blob for c in columns})
        )
        await s.commit()


@pytest.mark.asyncio
async def test_a_damaged_write_record_reads_as_no_labels_and_keeps_the_transaction(
    session_factory,  # noqa: F811
):
    h, failed = await _failed_world(session_factory)
    await _damage(session_factory, failed.id, "writes")
    async with session_factory() as s:
        state = (
            await s.execute(
                select(AutomationRunState).where(AutomationRunState.run_id == failed.id)
            )
        ).scalar_one()
        owner = h.ids["owner"]
        assert await read_write_labels(s, state, owner) == []
        assert (await s.execute(select(1))).scalar_one() == 1


@pytest.mark.asyncio
async def test_a_damaged_stored_state_is_a_resume_state_error_not_a_raw_error(
    session_factory,  # noqa: F811
):
    h, failed = await _failed_world(session_factory)
    await _damage(session_factory, failed.id, "step_outputs")
    async with session_factory() as s:
        state = (
            await s.execute(
                select(AutomationRunState).where(AutomationRunState.run_id == failed.id)
            )
        ).scalar_one()
        with pytest.raises(ResumeStateError):
            await open_run_state(s, state, h.ids["owner"])


@pytest.mark.asyncio
async def test_the_run_list_and_the_delivery_thread_survive_a_damaged_write_record(
    session_factory,  # noqa: F811
):
    h, failed = await _failed_world(session_factory)
    await _damage(session_factory, failed.id, "writes")
    async with h.client() as c:
        (row,) = await h.list_runs(c)
        assert row["can_retry"] is True and row["wrote_tools"] == []
        r = await c.get(f"/api/conversations/{row['conversation_id']}")
        assert r.status_code == 200, r.text
        tagged = [m for m in r.json()["messages"] if m["run_retry"] is not None]
        assert len(tagged) == 1 and tagged[0]["run_retry"]["wrote_tools"] == []
