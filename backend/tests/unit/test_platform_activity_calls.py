"""Platform activity instrumentation, the hermetic half:
the holder ContextVar, the in-flight registry, ``TrackedModel`` and the tool-call
chokepoint, the turn runner's holder, the request middleware and the snapshot
shape. No database."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.function import AgentInfo, DeltaToolCalls, FunctionModel

from backend.activity import inflight
from backend.activity.holder import (
    Holder,
    HolderKind,
    current_holder,
    holder_scope,
)
from backend.activity.process import IDENTITY, build_application_name
from backend.activity.snapshot import ProcessSnapshot, build_snapshot
from backend.activity.tracked_model import TrackedModel
from backend.constants import POSTGRES_APPLICATION_NAME_MAX_BYTES
from backend.middleware.activity import ActivityHolderMiddleware
from backend.providers.labels import ModelLabel, model_label, tag_model
from backend.providers.retry_policy import RetryPolicy, RetrySettings, retry_policy_of
from backend.providers.retry_policy import tag_retry_policy as tag_policy
from backend.turns import InProcessTurnRunner, TurnContext, TurnRequest

MESSAGES: list[ModelMessage] = [ModelRequest.user_text_prompt("hi")]
PARAMS = ModelRequestParameters()


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    assert inflight.model_calls_in_flight() == []
    assert inflight.tool_calls_in_flight() == []


def _tracked(function=None, stream_function=None, model_id=None) -> TrackedModel:
    model = TrackedModel(
        FunctionModel(function, stream_function=stream_function), model_id or uuid.uuid4()
    )
    tag_model(model, ModelLabel(display_name="Shown", identifier="ident", provider="Prov"))
    return model


# --- identity -------------------------------------------------------------------


def test_application_name_fits_postgres_with_the_listen_suffix_and_cuts_the_host_not_the_pid():
    name = build_application_name("worker", "h" * 200, 4242)
    assert name.startswith("collhive-worker-h")
    assert name.endswith("-4242")
    assert len((name + ":listen").encode()) <= POSTGRES_APPLICATION_NAME_MAX_BYTES
    assert len(IDENTITY.application_name) <= POSTGRES_APPLICATION_NAME_MAX_BYTES - len(":listen")
    assert IDENTITY.listen_application_name == IDENTITY.application_name + ":listen"
    assert IDENTITY.label == f"{IDENTITY.host}:{IDENTITY.pid}"


# --- the holder -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_outside_any_scope_the_holder_is_system_labelled_with_the_task_name():
    holder = await asyncio.create_task(_read_holder(), name="my-reaper")
    assert holder.kind == HolderKind.SYSTEM
    assert holder.label == "my-reaper"
    assert holder.user_id is None


async def _read_holder() -> Holder:
    return current_holder()


def test_outside_a_task_the_system_label_is_unknown():
    assert current_holder().label == "unknown"


@pytest.mark.asyncio
async def test_a_scope_sets_the_holder_and_restores_the_previous_one():
    user = uuid.uuid4()
    with holder_scope(Holder(kind=HolderKind.TURN, user_id=user, label="x")):
        assert current_holder().user_id == user
        with holder_scope(Holder(kind=HolderKind.AUTOMATION_RUN, label="inner")):
            assert current_holder().kind == HolderKind.AUTOMATION_RUN
        assert current_holder().kind == HolderKind.TURN
    assert current_holder().kind == HolderKind.SYSTEM


# --- model calls in flight ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_model_call_is_visible_while_it_runs_and_gone_after_success():
    gate = asyncio.Event()
    seen: list = []

    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.extend(inflight.model_calls_in_flight())
        await gate.wait()
        return ModelResponse(parts=[TextPart("ok")])

    model_id = uuid.uuid4()
    model = _tracked(fn, model_id=model_id)
    user = uuid.uuid4()
    with holder_scope(Holder(kind=HolderKind.TURN, user_id=user, label="chat turn")):
        task = asyncio.create_task(model.request(MESSAGES, None, PARAMS))
        for _ in range(50):
            if seen:
                break
            await asyncio.sleep(0.01)
        assert len(seen) == 1
        call = seen[0]
        assert (call.model_id, call.model_display_name, call.provider_name) == (
            model_id,
            "Shown",
            "Prov",
        )
        assert call.holder.user_id == user
        gate.set()
        await task
    assert inflight.model_calls_in_flight() == []


@pytest.mark.asyncio
async def test_a_model_call_is_gone_after_an_exception():
    async def fn(messages, info):
        assert len(inflight.model_calls_in_flight()) == 1
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await _tracked(fn).request(MESSAGES, None, PARAMS)
    assert inflight.model_calls_in_flight() == []


@pytest.mark.asyncio
async def test_a_model_call_is_gone_after_cancellation():
    started = asyncio.Event()

    async def fn(messages, info):
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(_tracked(fn).request(MESSAGES, None, PARAMS))
    await started.wait()
    assert len(inflight.model_calls_in_flight()) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inflight.model_calls_in_flight() == []


@pytest.mark.asyncio
async def test_a_streamed_model_call_is_visible_for_the_whole_stream_and_gone_after():
    during: list[int] = []

    async def stream(messages, info) -> AsyncIterator[str | DeltaToolCalls]:
        yield "a"
        during.append(len(inflight.model_calls_in_flight()))
        yield "b"

    model = _tracked(stream_function=stream)
    async with model.request_stream(MESSAGES, None, PARAMS) as response:
        async for _ in response:
            pass
        # Still inside the stream's context manager: still in flight.
        during.append(len(inflight.model_calls_in_flight()))
    assert during == [1, 1]
    assert inflight.model_calls_in_flight() == []


@pytest.mark.asyncio
async def test_a_streamed_model_call_is_gone_after_an_exception_and_after_cancellation():
    async def stream(messages, info):
        yield "a"

    model = _tracked(stream_function=stream)
    with pytest.raises(RuntimeError):
        async with model.request_stream(MESSAGES, None, PARAMS):
            assert len(inflight.model_calls_in_flight()) == 1
            raise RuntimeError("mid-stream")
    assert inflight.model_calls_in_flight() == []

    entered = asyncio.Event()

    async def hold() -> None:
        async with model.request_stream(MESSAGES, None, PARAMS):
            entered.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(hold())
    await entered.wait()
    assert len(inflight.model_calls_in_flight()) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inflight.model_calls_in_flight() == []


# --- the wrapper is transparent -------------------------------------------------------


def test_the_wrapper_keeps_labels_retry_policy_and_attributes_of_the_wrapped_model():
    inner = FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("x")]), model_name="inner-x")
    policy = RetryPolicy(RetrySettings())
    tag_policy(inner, policy)
    inner.some_sdk_attribute = "kept"
    wrapped = TrackedModel(inner, uuid.uuid4())
    tag_model(wrapped, ModelLabel(display_name="D", identifier="inner-x", provider="P"))
    assert wrapped.model_name == inner.model_name
    assert model_label(wrapped).display_name == "D"
    assert retry_policy_of(wrapped) is policy
    assert wrapped.some_sdk_attribute == "kept"  # type: ignore[attr-defined]
    assert wrapped.system == inner.system
    assert wrapped.profile is inner.profile
    # Untagged: named by the provider identifier, as before.
    assert model_label(TrackedModel(inner)).display_name == "inner-x"


@pytest.mark.unattributed_model_calls("exercises the wrapper under a bare Agent on purpose")
@pytest.mark.asyncio
async def test_an_agent_runs_over_the_wrapper_for_both_run_and_stream():
    from pydantic_ai import Agent

    async def stream(messages, info):
        yield "streamed"

    def fn(messages, info):
        return ModelResponse(parts=[TextPart("plain")])

    model = _tracked(fn, stream)
    agent = Agent(model)
    assert (await agent.run("q")).output == "plain"
    async with agent.run_stream("q") as result:
        assert await result.get_output() == "streamed"
    assert inflight.model_calls_in_flight() == []


# --- tool calls in flight --------------------------------------------------------------


class _Server:
    display_name = "Billing"


def _subagent():
    from backend.agents.groups.base import PersonaSubagent

    return PersonaSubagent(uuid.uuid4(), None)


async def _call_dispatch(subagent, **extra):
    server_id = uuid.uuid4()
    return await subagent._dispatch_tool_call(
        None,
        {"secret": "x"},
        mcp_server=_Server(),
        mcp_server_id=server_id,
        mcp_tool="lookup",
        user_id=uuid.uuid4(),
        **extra,
    ), server_id


@pytest.mark.asyncio
async def test_a_tool_call_is_tracked_around_the_dispatch_chokepoint_and_removed_after():
    subagent = _subagent()
    seen: list = []

    async def untracked(self, skill, arguments, **kwargs):
        seen.extend(inflight.tool_calls_in_flight())
        return "result", "mcp"

    with patch.object(type(subagent), "_dispatch_tool_call_untracked", untracked):
        (result, server_id) = await _call_dispatch(subagent)
    assert result == ("result", "mcp")
    assert [(c.tool_name, c.mcp_server_id, c.server_display_name) for c in seen] == [
        ("lookup", server_id, "Billing")
    ]
    assert inflight.tool_calls_in_flight() == []


@pytest.mark.asyncio
async def test_a_tool_call_is_removed_after_an_exception_and_after_cancellation():
    subagent = _subagent()
    started = asyncio.Event()

    async def boom(self, skill, arguments, **kwargs):
        raise RuntimeError("tool failed")

    async def hang(self, skill, arguments, **kwargs):
        started.set()
        await asyncio.sleep(60)

    with patch.object(type(subagent), "_dispatch_tool_call_untracked", boom):
        with pytest.raises(RuntimeError):
            await _call_dispatch(subagent)
    assert inflight.tool_calls_in_flight() == []

    with patch.object(type(subagent), "_dispatch_tool_call_untracked", hang):
        task = asyncio.create_task(_call_dispatch(subagent))
        await started.wait()
        assert len(inflight.tool_calls_in_flight()) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert inflight.tool_calls_in_flight() == []


@pytest.mark.asyncio
async def test_a_registry_failure_never_breaks_the_call_it_observes():
    with patch.object(inflight, "current_holder", side_effect=RuntimeError("registry broke")):
        async with inflight.track_tool_call(
            tool_name="t", mcp_server_id=None, server_display_name=None
        ):
            pass
        async with inflight.track_model_call(
            model_id=None, model_display_name="m", provider_name=None
        ):
            pass


@pytest.fixture(autouse=True)
def _no_database_for_the_closing_activity():
    """Hermetic file: a turn body that binds a prompt but sets no
    outcome makes the runner read the closing activity from the database in a
    task of its own - on the app's real engine, whose connection the test's
    closing loop then strands idle in a transaction. None here."""

    async def _none(*_args, **_kwargs):
        return None

    with patch("backend.services.conversation_activity.conversation_activity", _none):
        yield


# --- the turn runner sets the holder ----------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_runs_as_a_turn_holder_with_its_user_conversation_and_prompt_ids():
    runner = InProcessTurnRunner(2)
    user, conv, prompt = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    seen: list[Holder] = []

    class Origin:
        async def send(self, frame):
            return None

    async def body(ctx: TurnContext) -> None:
        seen.append(current_holder())
        ctx.bind_prompt(prompt, uuid.uuid4(), "turn-1")
        seen.append(current_holder())

    runner.start(TurnRequest(user_id=user, conversation_id=conv, origin=Origin(), body=body))
    for _ in range(300):
        if len(seen) == 2:
            break
        await asyncio.sleep(0.01)
    await runner.shutdown(1.0)
    assert len(seen) == 2
    first, second = seen
    assert (first.kind, first.user_id, first.conversation_id) == (HolderKind.TURN, user, conv)
    assert first.turn_id is None  # the prompt is not stored yet
    assert second.turn_id == prompt
    assert second.user_id == user and second.conversation_id == conv


@pytest.mark.asyncio
async def test_a_new_conversation_is_added_to_the_turn_holder_when_it_is_bound():
    runner = InProcessTurnRunner(2)
    user, conv = uuid.uuid4(), uuid.uuid4()
    seen: list[Holder] = []

    class Origin:
        async def send(self, frame):
            return None

    async def body(ctx: TurnContext) -> None:
        assert current_holder().conversation_id is None
        ctx.bind_conversation(conv)
        seen.append(current_holder())

    runner.start(TurnRequest(user_id=user, conversation_id=None, origin=Origin(), body=body))
    for _ in range(300):
        if seen:
            break
        await asyncio.sleep(0.01)
    await runner.shutdown(1.0)
    assert seen and seen[0].conversation_id == conv


# --- the request middleware ----------------------------------------------------------------


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(ActivityHolderMiddleware)

    @app.get("/api/things/{thing_id}")
    async def thing(thing_id: str) -> dict:
        holder = current_holder()
        return {"kind": holder.kind, "label": holder.label, "user": holder.user_id}

    @app.get("/api/plain")
    async def plain() -> dict:
        return {"label": current_holder().label}

    return app


@pytest.mark.asyncio
async def test_a_request_is_labelled_with_the_route_template_never_the_raw_path():
    secret_id = "11111111-2222-3333-4444-555555555555"
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as client:
        body = (await client.get(f"/api/things/{secret_id}")).json()
        plain = (await client.get("/api/plain")).json()
    assert body == {"kind": "request", "label": "GET /api/things/{thing_id}", "user": None}
    assert secret_id not in json.dumps(body)
    assert plain["label"] == "GET /api/plain"


def test_a_request_no_route_matched_is_labelled_unmatched():
    from backend.activity.holder import request_label

    assert request_label({"type": "http", "method": "POST", "path": "/nope/123"}) == (
        "POST unmatched"
    )
    assert request_label({"type": "websocket"}) == "WS unmatched"


def test_the_app_registers_the_request_middleware():
    from backend.main import create_app

    assert ActivityHolderMiddleware in [m.cls for m in create_app().user_middleware]


# --- the snapshot has a pinned shape ----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_snapshot_is_the_pinned_shape_and_rejects_anything_else():
    async with inflight.track_tool_call(tool_name="t", mcp_server_id=None, server_display_name="S"):
        data = build_snapshot(chat_slots=lambda: (1, 4), listen_connected=lambda: True)
    assert set(data) == {
        "pool",
        "listen_connected",
        "chat_slots",
        "connections",
        "model_calls",
        "tool_calls",
    }
    assert data["chat_slots"] == {"in_use": 1, "cap": 4}
    assert data["listen_connected"] is True
    assert data["tool_calls"][0]["tool_name"] == "t"
    ProcessSnapshot.model_validate(data)
    with pytest.raises(ValidationError):
        ProcessSnapshot.model_validate({**data, "prompt": "a secret"})
    bad = json.loads(json.dumps(data))
    bad["tool_calls"][0]["arguments"] = {"q": "secret"}
    with pytest.raises(ValidationError):
        ProcessSnapshot.model_validate(bad)


@pytest.mark.asyncio
async def test_a_default_named_asyncio_task_is_labelled_unnamed_task_so_they_group():
    async def label():
        return current_holder().label

    labels = [await asyncio.create_task(label()) for _ in range(3)]  # Task-<n>, all different
    named = await asyncio.create_task(label(), name="my-reaper")
    assert labels == ["unnamed task"] * 3
    assert named == "my-reaper"
