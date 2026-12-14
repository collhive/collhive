"""``download_file`` in an automation run (decision 2026-10-20):
the file lands on the run's monitoring message (the run log) and is copied
onto the chat delivery's message in its delivery thread, through the same
file pipeline an execution environment's output uses; a refused call stores
nothing.

Real Postgres and the real scheduler batch like
``test_automation_output_files.py``, whose builders this reuses; only the
step's model call is replaced by one that calls the REAL built-in dispatch
(``dispatch_builtin_tool``) the way the chokepoint does, into the step's
collector.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import SupervisorResult
from backend.automations.scheduler import _claim_and_run_batch
from backend.builtin_tools.dispatch import dispatch_builtin_tool
from backend.constants import BYTES_PER_MB
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AttachmentOrigin,
    AutomationBlockKind,
)
from backend.tests.integration.test_automation_engine_swap import (  # noqa: F401 - module fixtures
    _fetch_user_conversation_ids,
    _get_seeded_block,
    _make_graph_automation,
    _make_user_committed,
    _refresh_automation,
    seeded_blocks,
    webhook_delivery_block_id,
)
from backend.tests.integration.test_automation_output_files import _messages_with_files

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_RUNNER = "backend.automations.runner"

pytestmark = [pytest.mark.asyncio, pytest.mark.default_own_automation_persona]


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _calling_download_file(maker, user_id, arguments: dict):
    async def run(**kwargs):
        async with maker() as db:
            try:
                await dispatch_builtin_tool(db, "download_file", arguments, user_id=user_id)
            except ModelRetry:
                pass  # the model would read the refusal; the step goes on
        return SupervisorResult(response="Report ready.", persona_name="email")

    return AsyncMock(side_effect=run)


async def test_the_file_goes_to_the_run_log_and_the_chat_delivery(session_factory):
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)
    args = {"filename": "weekly", "extension": "csv", "content": "a,b\n1,2\n"}

    with patch(
        f"{_RUNNER}.run_free_prompt_step", _calling_download_file(session_factory, user.id, args)
    ):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    [(_, run_log_files)] = await _messages_with_files(session_factory, refreshed.conversation_id)
    assert [(a.filename, a.media_type, a.byte_size, a.origin) for a in run_log_files] == [
        ("weekly.csv", "text/csv", 8, AttachmentOrigin.SANDBOX_OUTPUT.value)
    ]
    [delivery_id] = (await _fetch_user_conversation_ids(session_factory, user.id)) - {
        refreshed.conversation_id
    }
    [(_, delivery_files)] = await _messages_with_files(session_factory, delivery_id)
    assert [(a.filename, a.media_type) for a in delivery_files] == [("weekly.csv", "text/csv")]


async def test_an_oversize_file_stores_nothing_in_either_thread(session_factory):
    chat_block = await _get_seeded_block(session_factory, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(session_factory)
    automation = await _make_graph_automation(session_factory, user.id, delivery_block=chat_block)
    args = {
        "filename": "huge",
        "extension": "txt",
        "content": "a" * (25 * BYTES_PER_MB + 1),  # over the 25 MB default
    }

    with patch(
        f"{_RUNNER}.run_free_prompt_step", _calling_download_file(session_factory, user.id, args)
    ):
        await _claim_and_run_batch(db_factory=session_factory)

    refreshed = await _refresh_automation(session_factory, automation.id)
    [(_, run_log_files)] = await _messages_with_files(session_factory, refreshed.conversation_id)
    assert run_log_files == []
    for conv_id in await _fetch_user_conversation_ids(session_factory, user.id):
        assert all(atts == [] for _, atts in await _messages_with_files(session_factory, conv_id))
