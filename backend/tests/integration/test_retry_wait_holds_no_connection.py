"""A model retry's wait never holds the caller's DB
connection "idle in transaction".

A retry may now wait a provider's Retry-After of up to an hour, per retry.
The caller's session has read by the time its model call fails (access, the
persona, the tool view), so its pooled connection sits inside an open
transaction; waiting like that pins one pooled connection per waiting turn,
and a rate-limit storm would exhaust a web process's pool. The engine
commits the session first (``release_session_during_retry_waits``), at both
levels — the transport's wait and the run loop's — the rule the
soft-limit pause follows (``test_tool_call_limits.py``'s
``test_the_pause_holds_no_connection_idle_in_a_transaction``, whose shape
these tests copy). Committed sessions, no ``db`` fixture: the run's own
connection is observed in ``pg_stat_activity`` from another one, during
the wait.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.agents import llm
from backend.db.constants import AiStepSource, ProviderKind
from backend.providers import retry_transport
from backend.providers.registry import _build_model
from backend.providers.retry_policy import RetrySettings
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.llm_wire import ERROR, URL, completion
from backend.tests.integration.conftest import clean_committed_world
from backend.tests.integration.test_persona_consult import _build_world
from backend.tests.integration.test_tool_call_limits import (
    ASYNC_URL,
    _Dispatched,
    _drain_background_tasks,
)

pytestmark = pytest.mark.default_own_automation_persona


@pytest_asyncio.fixture(autouse=True)
async def _truncate_after():
    """These tests commit their world (the run must own a real connection);
    each test starts from the file's clean slate again."""
    yield
    await clean_committed_world()


class _Observer:
    """Reads the run's connection state from a connection of its own."""

    def __init__(self) -> None:
        # Never the pooled connection the run may have handed back.
        self.engine = create_async_engine(ASYNC_URL, poolclass=NullPool)
        self.seen: list[tuple[str | None, list[str]]] = []
        self.pid: int | None = None

    async def observe(self) -> None:
        # The fire-and-forget trace writes (the `llm_retrying` row is written
        # right before the wait) run on their own connections; one caught
        # between its INSERT and its COMMIT reads "idle in transaction" for
        # a moment under load. Let them land first, so the count below sees
        # only connections held across the wait.
        await drain_pending_writes()
        async with self.engine.connect() as conn:
            state = (
                await conn.execute(
                    sql_text("SELECT state FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": self.pid},
                )
            ).scalar_one_or_none()
            # What is held, not only how many: a failure names the connection.
            idle_tx = [
                f"pid {row.pid} ({row.application_name!r}, since {row.xact_start}): {row.query}"
                for row in await conn.execute(
                    sql_text(
                        "SELECT pid, application_name, xact_start, left(query, 160) AS query"
                        " FROM pg_stat_activity WHERE datname = current_database()"
                        " AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
                    )
                )
            ]
        self.seen.append((state, idle_tx))


async def _world_and_session():
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        w = await _build_world(s)
        await s.commit()
    return engine, maker, w


async def _persona_run(model: Any, observer: _Observer) -> Any:
    engine, maker, w = await _world_and_session()
    try:
        async with maker() as turn_db:
            # The turn's session, as chat's: it has already read.
            observer.pid = (await turn_db.execute(sql_text("SELECT pg_backend_pid()"))).scalar_one()

            async def _resolve(model_id, _db):
                return model

            with (
                patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
                patch(
                    "backend.agents.groups.base.mcp_client.call_tool",
                    side_effect=_Dispatched().fn,
                ),
            ):
                result = await w.outer().run(
                    user_id=w.user.id,
                    audit_event_id=uuid.uuid4(),
                    sequence=0,
                    message="hello",
                    db=turn_db,
                )
        await _drain_background_tasks()
    finally:
        await engine.dispose()
        await observer.engine.dispose()
    return result


def _busy_once_then(text: str) -> FunctionModel:
    """A test double whose first request fails with a 503 (no transport of
    ours: the run loop's level retries it)."""
    calls: list[int] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        if len(calls) == 1:
            raise ModelHTTPError(status_code=503, model_name="double", body="")
        return ModelResponse(parts=[TextPart(text)])

    fn.calls = calls  # type: ignore[attr-defined]
    return FunctionModel(fn)


def _assert_released(observer: _Observer) -> None:
    [(state, idle_in_transaction)] = observer.seen
    assert state == "idle", f"the run's connection was {state!r} during the retry wait"
    assert idle_in_transaction == [], "held idle in a transaction during the wait"


@pytest.mark.asyncio
async def test_a_transport_retry_wait_holds_no_connection(wire, monkeypatch):
    """A 429 with ``retry-after: 30`` on a real model: during the
    transport's wait the run's connection is idle, not in a transaction."""
    observer = _Observer()

    async def _sleep(seconds: float) -> None:
        assert seconds == 30.0
        await observer.observe()

    monkeypatch.setattr(retry_transport, "_sleep", _sleep)
    wire.script((429, ERROR, {"retry-after": "30"}), (200, completion("after the wait"), None))
    model = _build_model(
        "gpt-4o", ProviderKind.OPENAI, URL, "sk-dummy", retry_settings=RetrySettings(max_retries=2)
    )
    await _persona_run(model, observer)
    assert len(wire.requests) == 2
    _assert_released(observer)


@pytest.mark.asyncio
async def test_a_loop_retry_wait_holds_no_connection(monkeypatch):
    observer = _Observer()

    async def _sleep(seconds: float) -> None:
        await observer.observe()

    monkeypatch.setattr(llm, "_loop_sleep", _sleep)
    model = _busy_once_then("after the loop's wait")
    await _persona_run(model, observer)
    assert len(model.function.calls) == 2  # the 503, then the retry
    _assert_released(observer)


@pytest.mark.asyncio
async def test_an_automation_ai_step_retry_wait_holds_no_connection(monkeypatch):
    """A ``free_prompt`` AI step through the automation runner's
    ``_execute_ai_step``: the step's session is released during the wait."""
    from backend.automations.runner import _execute_ai_step

    observer = _Observer()

    async def _sleep(seconds: float) -> None:
        await observer.observe()

    monkeypatch.setattr(llm, "_loop_sleep", _sleep)
    model = _busy_once_then("Here is your digest.")
    engine, maker, w = await _world_and_session()

    async def _resolve(model_id, _db):
        return model

    async def _no_persist(db, conversation, content, *, automation_run_id=None):
        return None

    class _Automation:
        id = uuid.uuid4()
        name = "digest"

    try:
        async with maker() as step_db:
            observer.pid = (await step_db.execute(sql_text("SELECT pg_backend_pid()"))).scalar_one()
            with (
                patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
                patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve),
                patch("backend.automations.runner.persist_user_message", side_effect=_no_persist),
                patch(
                    "backend.automations.runner.persist_assistant_message",
                    side_effect=_no_persist,
                ),
                patch("backend.automations.runner.write_audit_event"),
            ):
                out = await _execute_ai_step(
                    step_db,
                    automation=_Automation(),
                    automation_instance_id=uuid.uuid4(),
                    owner_id=w.user.id,
                    user_role_name="user",
                    conversation=object(),
                    ceiling="read_only",
                    prompt="Summarise today.",
                    automation_run_id=uuid.uuid4(),
                    trigger="scheduled",
                    source=AiStepSource.FREE_PROMPT,
                    source_skill_id=None,
                    run_persona_id=w.persona_a.id,
                )
        await _drain_background_tasks()
    finally:
        await engine.dispose()
        await observer.engine.dispose()
    assert out == "Here is your digest."
    _assert_released(observer)


# ---------------------------------------------------------------------------
# The wraps no PersonaSubagent run covers on its own
# ---------------------------------------------------------------------------


def _busy_once(respond):
    """A FunctionModel whose first request fails with a 503 (a loop-level
    retry), then answers with ``respond(messages, info)``."""
    calls: list[int] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        if len(calls) == 1:
            raise ModelHTTPError(status_code=503, model_name="double", body="")
        return respond(messages, info)

    fn.calls = calls  # type: ignore[attr-defined]
    return FunctionModel(fn)


@pytest.mark.asyncio
async def test_a_routing_retry_wait_holds_no_connection(monkeypatch):
    """Two personas selected: the Supervisor's routing call is busy once and
    then clarifies — no persona runs, so only ``Supervisor.run``'s own wrap
    can release the turn's session during the routing call's wait."""
    from backend.agents.supervisor import Supervisor
    from backend.tests.integration.test_persona_routing import (
        _RoutingCapture,
        _two_selected,
        _world,
    )

    observer = _Observer()

    async def _sleep(seconds: float) -> None:
        await observer.observe()

    monkeypatch.setattr(llm, "_loop_sleep", _sleep)
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            w = await _world(s)
            _pa, _pb, conversation = await _two_selected(s, w)
            await s.commit()
        clarify = _RoutingCapture(target=None).model().function
        routing = _busy_once(clarify)

        async def _resolve(model_id, _db):
            return routing

        async with maker() as turn_db:
            observer.pid = (await turn_db.execute(sql_text("SELECT pg_backend_pid()"))).scalar_one()
            with patch("backend.agents.supervisor.resolve_model", side_effect=_resolve):
                result = await Supervisor().run(
                    user_id=w.user.id,
                    audit_event_id=uuid.uuid4(),
                    sequence=1,
                    message="hi",
                    db=turn_db,
                    conversation_id=conversation.id,
                )
        await _drain_background_tasks()
    finally:
        await engine.dispose()
        await observer.engine.dispose()
    assert len(routing.function.calls) == 2  # the 503, then the clarify
    assert result.clarification_request is not None
    _assert_released(observer)


@pytest.mark.asyncio
async def test_an_automation_guard_retry_wait_holds_no_connection(monkeypatch):
    """An automation AI step whose Chat Policy guard is busy once and then
    blocks the prompt — no persona runs, so only the runner's own wrap
    (``_execute_ai_step``) can release the step's session during the
    guard's wait."""
    from pydantic_ai.messages import ToolCallPart

    from backend.automations.runner import _execute_ai_step, _UnattendedRunNeedsAttention
    from backend.tests.integration.test_ai_step_dispatch import (
        _enable_chat_policy_blacklist,
        _set_supervisor_model,
    )

    observer = _Observer()

    async def _sleep(seconds: float) -> None:
        await observer.observe()

    monkeypatch.setattr(llm, "_loop_sleep", _sleep)

    def _block(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="policy_verdict", args={"allowed": False, "reason": "blacklisted"}
                )
            ]
        )

    guard = _busy_once(_block)

    async def _resolve(model_id, _db):
        return guard

    async def _no_persist(db, conversation, content, *, automation_run_id=None):
        return None

    class _Automation:
        id = uuid.uuid4()
        name = "digest"

    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            w = await _build_world(s)
            await _set_supervisor_model(s, w.model_a.id)
            await _enable_chat_policy_blacklist(s, blacklist="anything about payroll")
            await s.commit()
        async with maker() as step_db:
            observer.pid = (await step_db.execute(sql_text("SELECT pg_backend_pid()"))).scalar_one()
            with (
                patch("backend.automations.ai_step_dispatch.resolve_model", side_effect=_resolve),
                patch(
                    "backend.agents.groups.base.resolve_model",
                    side_effect=AssertionError("the blocked step ran a persona"),
                ),
                patch("backend.automations.runner.persist_user_message", side_effect=_no_persist),
                patch(
                    "backend.automations.runner.persist_assistant_message",
                    side_effect=_no_persist,
                ),
                patch("backend.automations.runner.write_audit_event"),
                # The guard blocks the unattended step: it needs attention.
                pytest.raises(_UnattendedRunNeedsAttention),
            ):
                await _execute_ai_step(
                    step_db,
                    automation=_Automation(),
                    automation_instance_id=uuid.uuid4(),
                    owner_id=w.user.id,
                    user_role_name="user",
                    conversation=object(),
                    ceiling="read_only",
                    prompt="Summarise payroll.",
                    automation_run_id=uuid.uuid4(),
                    trigger="scheduled",
                    source=AiStepSource.FREE_PROMPT,
                    source_skill_id=None,
                    run_persona_id=w.persona_a.id,
                )
        await _drain_background_tasks()
    finally:
        await engine.dispose()
        await observer.engine.dispose()
    assert len(guard.function.calls) == 2  # the 503, then the verdict
    _assert_released(observer)
