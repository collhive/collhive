"""The turn's record of dispatched writes.

``PersonaSubagent`` records every explicitly mutating tool it dispatches
(``_mutating_for_call(...) is True`` — the classification) in the
chat turn's ``turn_dispatched_writes`` record (``TurnWrites``, one entry
per (server, tool), labelled ``"<tool> (<server display name>)"``);
``backend/api/chat.py`` sends it as a failed or paused turn's
``wrote_tools``. A dispatch that errored counts (the write may have landed
upstream) under every tool-error policy; a read-only or unclassified tool
never does; a repeat the guard refuses was not dispatched and is not
recorded twice; a nested consult's writes are the turn's too. Outside a
chat turn (no record set) nothing is recorded.

Drives the REAL ``PersonaSubagent`` tool loop on a pydantic-ai
``FunctionModel`` — the harness of test_repeat_call_guard.py.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents.groups.base import (
    ConsultTarget,
    PersonaSubagent,
    TurnWrites,
    turn_dispatched_writes,
)
from backend.constants import CONSULT_PERSONA_TOOL_NAME
from backend.db.constants import ToolErrorPolicy
from backend.mcp_client.client import McpCallError
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.integration.test_persona_routing import _make_model
from backend.tests.integration.test_repeat_call_guard import (
    _READ,
    _WRITE,
    _Mcp,
    _run_subagent,
    _Script,
    _world,
    db,  # noqa: F401 — pytest fixture
)

# The harness's server: display name "Inventory".
INVOICE = "create_order (Inventory)"


async def _recorded(db_, tools, calls) -> list[str]:
    w, persona = await _world(db_, tools)
    recorder = TurnWrites()
    token = turn_dispatched_writes.set(recorder)
    try:
        await _run_subagent(db_, w, persona, _Script(calls))
    finally:
        turn_dispatched_writes.reset(token)
    return recorder.labels


@pytest.mark.asyncio
async def test_a_dispatched_write_is_recorded(db):  # noqa: F811
    assert await _recorded(
        db,
        {"create_order": _WRITE, "list_items": _READ},
        [("list_items", {}), ("create_order", {"amount": 10})],
    ) == [INVOICE]


@pytest.mark.asyncio
async def test_read_only_and_unclassified_tools_are_not_recorded(db):  # noqa: F811
    assert (
        await _recorded(
            db,
            {"list_items": _READ, "mystery": None},
            [("list_items", {}), ("mystery", {"x": 1})],
        )
        == []
    )


@pytest.mark.asyncio
async def test_a_write_is_recorded_once_however_often_it_ran(db):  # noqa: F811
    assert await _recorded(
        db,
        {"create_order": _WRITE},
        [
            ("create_order", {"amount": 10}),
            ("create_order", {"amount": 20}),
            ("create_order", {"amount": 10}),  # an identical repeat: refused
        ],
    ) == [INVOICE]


async def _run_failing_write(db_, policy: str | None) -> tuple[list[str], bool]:
    """One write call whose dispatch fails, under *policy* (None: the run's
    own resolution, retry_read_only). Returns the record and whether the
    failure ended the run."""
    w, persona = await _world(db_, {"create_order": _WRITE})
    recorder = TurnWrites()

    async def _fails(*_args: Any, **_kwargs: Any) -> Any:
        raise McpCallError("upstream timed out", status_code=504)

    async def _resolve(_model_id, _db):
        return _Script([("create_order", {"amount": 10})]).model()

    patches = [
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_fails),
    ]
    if policy is not None:
        patches.append(
            patch(
                "backend.agents.groups.base._group_subagent.get_system_config",
                AsyncMock(return_value=SimpleNamespace(tool_error_policy=policy)),
            )
        )
    token = turn_dispatched_writes.set(recorder)
    ended = False
    try:
        for p in patches:
            p.start()
        try:
            await PersonaSubagent(persona.id, None).run(
                user_id=w.user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                message="bill them",
                db=db_,
            )
        except McpCallError:
            ended = True
    finally:
        for p in reversed(patches):
            p.stop()
        turn_dispatched_writes.reset(token)
    return recorder.labels, ended


@pytest.mark.asyncio
async def test_a_write_whose_dispatch_failed_is_recorded(db):  # noqa: F811
    """The upstream may have applied a write whose response failed — the
    record warns rather than assume it did not (retry_read_only: the write
    is not retried, the failure ends the run)."""
    assert await _run_failing_write(db, None) == ([INVOICE], True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "ends_the_run"),
    [(ToolErrorPolicy.TERMINATE, True), (ToolErrorPolicy.RETRY_ALL, False)],
)
async def test_a_failed_write_is_recorded_under_every_tool_error_policy(
    db,  # noqa: F811
    policy,
    ends_the_run,
):
    """Under `terminate` and `retry_all` the policy never reads `mutating`,
    so the record classifies the tool itself (the `mutating=None` branch)."""
    assert await _run_failing_write(db, policy) == ([INVOICE], ends_the_run)


@pytest.mark.asyncio
async def test_a_write_made_inside_a_nested_consult_is_recorded(db):  # noqa: F811
    """The outer persona only consults persona B; B's own run dispatches the
    write. It is the turn's write all the same."""
    w, persona = await _world(db, {"create_order": _WRITE})
    b_model = await _make_model(db, w.provider.id)
    persona_b = await make_persona(db, model_id=b_model.id, name=f"b-{uuid.uuid4().hex[:8]}")
    await attach_server(db, persona_b.id, w.server.id, None)
    await connect(db, w.user.id, persona_b.id)

    outer = _Script(
        [(CONSULT_PERSONA_TOOL_NAME, {"persona": str(persona_b.id), "question": "bill them"})]
    )
    b_n = [0]

    def b_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        b_n[0] += 1
        if b_n[0] == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="create_order", args={"amount": 10})]
            )
        return ModelResponse(parts=[TextPart(content="B billed them")])

    async def b_stream(messages: list[ModelMessage], info: AgentInfo):
        yield "B billed them"

    async def _resolve(model_id, _db):
        if model_id == b_model.id:
            return FunctionModel(b_fn, stream_function=b_stream)
        return outer.model()

    mcp = _Mcp()
    recorder = TurnWrites()
    token = turn_dispatched_writes.set(recorder)
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp.call),
        ):
            await PersonaSubagent(persona.id, None).run(
                user_id=w.user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                message="bill them",
                db=db,
                consultable=(
                    ConsultTarget(
                        persona_id=persona_b.id,
                        persona_name=persona_b.name,
                        description="B",
                    ),
                ),
            )
    finally:
        turn_dispatched_writes.reset(token)

    assert mcp.dispatched == [("create_order", {"amount": 10})]
    assert recorder.labels == [INVOICE]


@pytest.mark.asyncio
async def test_nothing_is_recorded_outside_a_chat_turn(db):  # noqa: F811
    """No record set (an automation step): the run classifies nothing for it
    and leaves the ContextVar unset."""
    w, persona = await _world(db, {"create_order": _WRITE})
    with patch(
        "backend.agents.groups.base._mutating_for_call",
        side_effect=AssertionError("no classification without a record"),
    ):
        result, mcp, _ = await _run_subagent(
            db, w, persona, _Script([("create_order", {"amount": 10})])
        )
    assert mcp.dispatched == [("create_order", {"amount": 10})]
    assert turn_dispatched_writes.get() is None
