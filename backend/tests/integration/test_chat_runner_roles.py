# ruff: noqa: F811 - the shared fixtures are imported by name
"""Which process runs chat turns, through the real
``main.lifespan``: ``PROCESS_ROLE=all`` runs an in-process chat runner (a
single-container install keeps working), ``web`` runs none - it only enqueues -
and a stopped process takes its presence row with it."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from sqlalchemy import select

import backend.main as main
from backend.constants import ENV_PROCESS_ROLE
from backend.db.models.conversations import Message
from backend.db.models.platform import ChatRunnerRow
from backend.tests.integration.test_chat_runner_queue import queued_row
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    _truncate_after,
    session_factory,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_lifespan_shutdown_drain import (  # noqa: F401 - fixtures
    _skip_unrelated_startup_steps,
    default_engine,
)


async def _runners(maker):
    async with maker() as s:
        return list((await s.execute(select(ChatRunnerRow))).scalars().all())


async def _status(maker, message_id) -> str:
    async with maker() as s:
        return (
            await s.execute(select(Message.turn_status).where(Message.id == message_id))
        ).scalar_one()


@pytest.fixture
def ran(monkeypatch):
    """Replace the chat engine with a recorder: what a runner would have run."""
    claimed: list = []

    async def fake_turn(claimed_turn, ctx):
        claimed.append(claimed_turn.message_id)
        from backend.services.turn_heartbeat import end_turn_attempt

        await end_turn_attempt(claimed_turn.message_id, claimed_turn.claim)

    monkeypatch.setattr(main, "run_claimed_turn", fake_turn)
    return claimed


@pytest.mark.asyncio
async def test_all_mode_runs_an_in_process_runner_that_claims_from_the_same_queue(
    monkeypatch, default_engine, session_factory, ran
):
    monkeypatch.setenv(ENV_PROCESS_ROLE, "all")
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    row = await queued_row(session_factory, user.id, conv.id)
    async with main.lifespan(FastAPI()):
        deadline = asyncio.get_running_loop().time() + 15
        while ran != [row.id] and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
        assert ran == [row.id]  # claimed by the in-process runner
        [presence] = await _runners(session_factory)
        assert ":" in presence.label and presence.cap >= 1
    assert await _runners(session_factory) == []  # a clean stop removes its row
    assert await _status(session_factory, row.id) == "ended"


@pytest.mark.asyncio
async def test_web_mode_runs_no_turns_and_registers_no_runner(
    monkeypatch, default_engine, session_factory, ran
):
    monkeypatch.setenv(ENV_PROCESS_ROLE, "web")
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    row = await queued_row(session_factory, user.id, conv.id)
    async with main.lifespan(FastAPI()):
        await asyncio.sleep(4.5)  # longer than a poll (3 s): a runner would have run it
        assert ran == []
        assert await _runners(session_factory) == []
        assert await _status(session_factory, row.id) == "queued"  # it waits for a runner
    assert await _status(session_factory, row.id) == "queued"
