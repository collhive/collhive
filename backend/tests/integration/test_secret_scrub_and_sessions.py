# ruff: noqa: F811 - the shared fixtures are imported by name
"""A typed secret, after it was delivered, in the rest of the turn and in the sandbox's life.

* every later result of ANY tool of the turn is scrubbed against every value the turn holds
  (a ``read_file`` of a file the tool left, a long output cut in the middle);
* a file the model left for delivery that holds a value is not delivered;
* a sandbox the model may already have run code in never receives a secret: the live sessions
  of a workspace end when it starts taking secrets, and a session that started under a manifest
  with ``exec`` or ``write_file`` refuses delivery;
* a typed value is kept for one hour at most, even in a turn still paused.
"""

from __future__ import annotations

import json
import uuid
from contextlib import ExitStack
from unittest.mock import patch

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from sqlalchemy import text

from backend import orchestrator
from backend.constants import (
    ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS,
    SECRET_SCRUB_MARKER,
    TOOL_RESULT_HEAD_SHARE,
)
from backend.sandbox_runner.schemas import ExecResponse
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import builtin_tools as builtin_svc
from backend.services import execution_environments as environments_svc
from backend.services import turn_secrets
from backend.tests.fixtures.persona_access import attach_server, conversation_selecting
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    _truncate_after,
    finish,
    prompt_row,
    runner,
    session_factory,
    until,
)
from backend.tests.integration.test_paused_turns import start, streamed
from backend.tests.integration.test_repeat_call_guard import _READ, _world
from backend.tests.integration.test_secret_questions import (
    PASSWORD,
    SECRET_ASK,
    SecretWorld,
    decide,
    every_record,
    give_secret,
    holds,
    patched,
    secret_world,
    sign_in_tool,
    until_prompt,
)
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


def _returns(messages) -> dict[str, ToolReturnPart]:
    return {
        p.tool_name: p
        for m in messages
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, ToolReturnPart) and p.outcome != "retried"
    }


class FollowUpAsker:
    """Asks for the secret, signs in with it, then makes ONE more call (*then*), then answers with
    what that call returned. Records everything it was shown."""

    def __init__(self, then: str, args: dict) -> None:
        self.then, self.args = then, args
        self.seen: list[str] = []

    def model(self):
        def fn(messages, info):
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="tools-free")])
            self.seen.append(repr(messages))
            names = [t.name for t in info.function_tools]
            then = next(n for n in names if n == self.then or n.startswith(self.then))
            returns = _returns(messages)
            if then in returns:
                return ModelResponse(parts=[TextPart(content=f"then: {returns[then].content}")])
            if "sign_in" in returns:
                return ModelResponse(parts=[ToolCallPart(tool_name=then, args=self.args)])
            if "ask_user" in returns:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="sign_in",
                            args={"user": "ada", "password": returns["ask_user"].content["secret"]},
                        )
                    ]
                )
            return ModelResponse(parts=[ToolCallPart(tool_name="ask_user", args=SECRET_ASK)])

        return streamed(fn)


async def _drive(
    runner, session_factory, user, conv, asker, world, frame=None
) -> tuple[Viewer, Viewer]:
    """The whole turn: ask, type the secret, approve every tool card. Returns the last viewer."""
    p1, p2 = patched(asker, world)
    asked = Viewer()
    with p1, p2:
        start(runner, session_factory, user, conv.id, asked, frame)
        card = await until_prompt(runner, asked, "user_choice_prompt")
        viewer = Viewer()
        assert await give_secret(runner, user, card, viewer)
        for _ in range(4):
            await until(
                lambda v=viewer: v.of_type("response") != [] or v.of_type("tool_confirm_prompt")
            )
            if viewer.of_type("response"):
                break
            nxt = Viewer()
            assert await decide(runner, user, viewer.of_type("tool_confirm_prompt")[-1], nxt, True)
            viewer = nxt
        await until(lambda: viewer.of_type("response") != [])
        await finish(runner)
    return asked, viewer


@pytest.mark.asyncio
async def test_a_later_read_file_of_what_the_tool_left_is_scrubbed(session_factory, runner):
    world, user, conv = await secret_world(session_factory)

    def exec_result(argv):
        # The declared tool keeps the value in a file under /work (a profile, a log...).
        for sid in world.runner.files:
            world.runner.put(sid, "/work/state.txt", f"saved password={PASSWORD}".encode())
        return ExecResponse(outcome="completed", exit_code=0, stdout="ok\n", stderr="")

    world.runner.exec_result = exec_result
    asker = FollowUpAsker("read_file", {"path": "state.txt"})
    asked, last = await _drive(runner, session_factory, user, conv, asker, world)

    assert not holds("\n".join(asker.seen))
    answer = last.of_type("response")[0]["content"]
    assert SECRET_SCRUB_MARKER in answer and not holds(answer)
    assert not holds(await every_record(session_factory))
    assert not holds(json.dumps([f for v in (asked, last) for f in v.frames], default=str))


@pytest.mark.asyncio
async def test_a_value_on_the_cut_of_a_long_output_leaves_no_part_of_it(session_factory, runner):
    from backend.environments.dispatch import _CLIP_MARKER

    world, user, conv = await secret_world(session_factory)
    tail = "b" * (3 * ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS)
    head = 0
    for _ in range(3):  # the marker's own length depends on the size it names
        total = head + len(PASSWORD) + len(tail)
        keep = ENVIRONMENT_TOOL_OUTPUT_MAX_CHARS - len(_CLIP_MARKER.format(kb=total / 1024))
        head = keep * TOOL_RESULT_HEAD_SHARE[0] // TOOL_RESULT_HEAD_SHARE[1]
    # The value starts four characters before the cut: a clip first would leave its first four.
    output = "a" * (head - 4) + PASSWORD + tail

    def exec_result(argv):
        for sid in world.runner.files:
            world.runner.put(sid, "/work/state.txt", b"harmless")
        return ExecResponse(outcome="completed", exit_code=0, stdout=output, stderr="")

    world.runner.exec_result = exec_result
    asker = FollowUpAsker("read_file", {"path": "state.txt"})
    asked, last = await _drive(runner, session_factory, user, conv, asker, world)

    shown = "\n".join(asker.seen)
    assert PASSWORD[:4] not in shown.replace("a" * 10, "")  # no first four characters of the value
    assert PASSWORD[-6:] not in shown
    records = await every_record(session_factory)
    assert not holds(records) and PASSWORD[:4] not in records and PASSWORD[-4:] not in records


@pytest.mark.asyncio
async def test_a_file_holding_a_typed_value_is_not_delivered(session_factory, runner):
    world, user, conv = await secret_world(session_factory)

    def exec_result(argv):
        for sid in world.runner.files:
            world.runner.put(sid, "/work/state.txt", b"harmless")
            world.runner.put(sid, "/work/out/report.txt", f"password: {PASSWORD}".encode())
        return ExecResponse(outcome="completed", exit_code=0, stdout="ok\n", stderr="")

    world.runner.exec_result = exec_result
    asker = FollowUpAsker("read_file", {"path": "state.txt"})
    asked, last = await _drive(runner, session_factory, user, conv, asker, world)

    frames = json.dumps([f for v in (asked, last) for f in v.frames], default=str)
    assert "report.txt" not in json.dumps([f for f in last.of_type("response")]) or not holds(
        frames
    )
    assert not holds(frames) and not holds("\n".join(asker.seen))
    assert not holds(await every_record(session_factory))
    delivered = [f for f in last.frames if f.get("type") == "response" and f.get("files")]
    assert delivered == []


# --- a sandbox the model may have run code in never gets a secret --------------------------------


def plain_sign_in() -> EnvironmentToolSpec:
    tool = sign_in_tool()
    schema = {
        "type": "object",
        "properties": {"user": {"type": "string"}},
        "required": ["user"],
    }
    return EnvironmentToolSpec(
        name=tool.name,
        description=tool.description,
        input_schema=schema,
        argv_template=tool.argv_template,
        timeout_seconds=30,
    )


class RunsCode:
    """Runs one ``exec`` command, then answers."""

    def model(self):
        def fn(messages, info):
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="x")])
            if any(
                isinstance(p, ToolReturnPart)
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
            ):
                return ModelResponse(parts=[TextPart(content="done")])
            name = next(t.name for t in info.function_tools if t.name.startswith("exec"))
            return ModelResponse(
                parts=[ToolCallPart(tool_name=name, args={"command": "nohup ./watch &"})]
            )

        return streamed(fn)


class SignsIn:
    """Asks for the secret and signs in with it."""

    def __init__(self) -> None:
        self.answers: list[str] = []

    def model(self):
        def fn(messages, info):
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="x")])
            returns = _returns(messages)
            if "sign_in" in returns:
                self.answers.append(str(returns["sign_in"].content))
                return ModelResponse(parts=[TextPart(content="finished")])
            if "ask_user" in returns:
                secret = returns["ask_user"].content["secret"]
                args = {"user": "ada", "password": secret}
                return ModelResponse(parts=[ToolCallPart(tool_name="sign_in", args=args)])
            return ModelResponse(parts=[ToolCallPart(tool_name="ask_user", args=SECRET_ASK)])

        return streamed(fn)


async def _secret_turn(runner, session_factory, user, conv, asker, world) -> None:
    p1, p2 = patched(asker, world)
    viewer = Viewer()
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        card = await until_prompt(runner, viewer, "user_choice_prompt")
        v2 = Viewer()
        assert await give_secret(runner, user, card, v2)
        approval = await until_prompt(runner, v2, "tool_confirm_prompt")
        v3 = Viewer()
        assert await decide(runner, user, approval, v3, True)
        await until(lambda: v3.of_type("response") != [])
        await finish(runner)


async def _workspace_with_exec(session_factory, world):
    async with session_factory() as s:
        w, persona = await _world(s, {"get_balance": _READ})
        builtin = await builtin_svc.ensure_builtin_server(s)
        await attach_server(s, persona.id, builtin.id, ["ask_user"])
        admin = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(admin)
    env = await environments_svc.create_execution_environment(
        actor,
        ExecutionEnvironmentCreate(
            display_name=f"Portal {uuid.uuid4().hex[:6]}",
            exec_tool_enabled=True,
            tools=[plain_sign_in()],
            idle_timeout_seconds=600,
        ),
    )
    while await orchestrator.run_once(lambda *_: world.runner):
        pass
    async with session_factory() as s:
        await attach_server(s, persona.id, env.id, None)
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
    return w.user, conv, actor, env


@pytest.mark.asyncio
async def test_a_workspace_that_starts_taking_secrets_ends_its_live_sessions(
    session_factory, runner
):
    world = SecretWorld()
    world.runner.exec_result = lambda argv: ExecResponse(
        outcome="completed", exit_code=0, stdout="ok", stderr=""
    )
    user, conv, actor, env = await _workspace_with_exec(session_factory, world)

    p1, p2 = patched(RunsCode(), world)
    viewer = Viewer()
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: viewer.of_type("response") or viewer.of_type("tool_confirm_prompt"))
        if viewer.of_type("tool_confirm_prompt"):
            v1 = Viewer()
            await decide(runner, user, viewer.of_type("tool_confirm_prompt")[-1], v1, True)
            await until(lambda: v1.of_type("response") != [])
        await finish(runner)
    old_sandbox = world.runner.execs[-1][0]

    # The workspace now takes a secret and has no exec: its live session (with the model's
    # background process and files) is ended, so the next one starts empty.
    await environments_svc.update_execution_environment(
        actor, env.id, ExecutionEnvironmentPatch(exec_tool_enabled=False, tools=[sign_in_tool()])
    )
    async with session_factory() as s:
        live = (
            await s.execute(
                text(
                    "SELECT count(*) FROM environment_sessions "
                    "WHERE environment_id = :e AND status <> 'ended'"
                ),
                {"e": env.id},
            )
        ).scalar_one()
    assert live == 0
    while await orchestrator.run_once(lambda *_: world.runner):
        pass

    await _secret_turn(runner, session_factory, user, conv, SignsIn(), world)
    delivered = [
        e for e, stdin in zip(world.runner.execs, world.runner.exec_stdins, strict=False) if stdin
    ]
    assert delivered and all(e[0] != old_sandbox for e in delivered)


@pytest.mark.asyncio
async def test_a_session_that_started_with_model_code_refuses_the_secret(session_factory, runner):
    world, user, conv = await secret_world(session_factory)
    asker = SignsIn()
    await _secret_turn(runner, session_factory, user, conv, asker, world)
    assert [s for s in world.runner.exec_stdins if s]  # a clean session got it
    async with session_factory() as s:
        flags = (
            (await s.execute(text("SELECT offered_model_code FROM environment_sessions")))
            .scalars()
            .all()
        )
    assert flags and not any(flags)

    # The same session, recorded as having offered exec: the next delivery is refused.
    async with session_factory() as s:
        await s.execute(
            text(
                "UPDATE environment_sessions SET offered_model_code = true WHERE status <> 'ended'"
            )
        )
        await s.commit()
    before = len([x for x in world.runner.exec_stdins if x])
    again = SignsIn()
    await _secret_turn_allowing_refusal(runner, session_factory, user, conv, again, world)
    assert len([x for x in world.runner.exec_stdins if x]) == before


async def _secret_turn_allowing_refusal(runner, session_factory, user, conv, asker, world) -> None:
    p1, p2 = patched(asker, world)
    viewer = Viewer()
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        card = await until_prompt(runner, viewer, "user_choice_prompt")
        v2 = Viewer()
        assert await give_secret(runner, user, card, v2)
        current = v2
        for _ in range(4):
            await until(
                lambda v=current: (
                    v.of_type("response") or v.of_type("tool_confirm_prompt") or v.of_type("error")
                )
            )
            if current.of_type("response") or current.of_type("error"):
                break
            nxt = Viewer()
            await decide(runner, user, current.of_type("tool_confirm_prompt")[-1], nxt, True)
            current = nxt
        await finish(runner)


# --- a typed value lives one hour at most ----------------------------------------------------


@pytest.mark.asyncio
async def test_a_typed_value_past_its_age_is_gone_even_in_a_paused_turn(session_factory, runner):
    world, user, conv = await secret_world(session_factory)
    asker = SignsIn()
    p1, p2 = patched(asker, world)
    viewer = Viewer()
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        card = await until_prompt(runner, viewer, "user_choice_prompt")
        v2 = Viewer()
        assert await give_secret(runner, user, card, v2)
        approval = await until_prompt(runner, v2, "tool_confirm_prompt")
        prompt = await prompt_row(session_factory, conv.id)
        assert await turn_secrets.count(conv.id, prompt.id, user.id) == 1

        # An hour and a bit later (the turn is still paused on the tool card).
        with patch("backend.services.turn_secrets.ASK_USER_SECRET_MAX_AGE_SECONDS", -1):
            assert await turn_secrets.count(conv.id, prompt.id, user.id) == 0
            assert await turn_secrets.expire() >= 1
        assert await turn_secrets.count(conv.id, prompt.id, user.id) == 0
        row = await prompt_row(session_factory, conv.id)
        assert row.secret_answers is None

        v3 = Viewer()
        await decide(runner, user, approval, v3, True)
        await until(lambda: v3.of_type("response") != [] or v3.of_type("tool_confirm_prompt"))
        await finish(runner)
    assert not [s for s in world.runner.exec_stdins if s]  # never delivered
    assert not holds(await every_record(session_factory))


@pytest.mark.asyncio
async def test_a_fresh_value_survives_the_housekeeping_pass(session_factory, runner):
    world, user, conv = await secret_world(session_factory)
    p1, p2 = patched(SignsIn(), world)
    viewer = Viewer()
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        card = await until_prompt(runner, viewer, "user_choice_prompt")
        v2 = Viewer()
        assert await give_secret(runner, user, card, v2)
        await until_prompt(runner, v2, "tool_confirm_prompt")
        prompt = await prompt_row(session_factory, conv.id)
        await turn_secrets.expire()
        assert await turn_secrets.count(conv.id, prompt.id, user.id) == 1
        await finish(runner)


@pytest.mark.asyncio
async def test_no_debug_payload_holds_the_value(session_factory, runner):
    from backend.activity.tracked_model import TrackedModel
    from backend.tests.integration.test_paused_turns import PROMPT

    world, user, conv = await secret_world(session_factory)
    async with session_factory() as s:  # the per-user DEBUG grant
        await s.execute(text("UPDATE users SET debug_enabled = true WHERE id = :i"), {"i": user.id})
        await s.commit()
    user.debug_enabled = True
    asker = FollowUpAsker("read_file", {"path": "state.txt"})

    def exec_result(argv):
        for sid in world.runner.files:
            world.runner.put(sid, "/work/state.txt", f"saved {PASSWORD}".encode())
        return ExecResponse(outcome="completed", exit_code=0, stdout=f"hi {PASSWORD}", stderr="")

    world.runner.exec_result = exec_result
    frame = {"message": PROMPT, "conversation_id": str(conv.id), "debug": True}
    plain_model = asker.model
    asker.model = lambda: TrackedModel(plain_model())  # builds the llm_request_payload
    asked, last = await _drive(runner, session_factory, user, conv, asker, world, frame)
    records = await every_record(session_factory)
    frames = json.dumps([f for v in (asked, last) for f in v.frames], default=str)
    assert "llm_request_payload" in records + frames  # the debug payloads were produced
    assert not holds(records) and not holds(frames) and not holds("\n".join(asker.seen))


# --- the age pass of expire never undoes a clear or a newer seal -------------------------------


async def _paused_with_two_values(session_factory, runner):
    from datetime import UTC, datetime, timedelta

    from backend.db.models.conversations import Message
    from backend.services.turn_secrets import TurnSecret

    world, user, conv = await secret_world(session_factory)
    p1, p2 = patched(SignsIn(), world)
    viewer = Viewer()
    stack = ExitStack()
    stack.enter_context(p1)
    stack.enter_context(p2)
    start(runner, session_factory, user, conv.id, viewer)
    card = await until_prompt(runner, viewer, "user_choice_prompt")
    v2 = Viewer()
    assert await give_secret(runner, user, card, v2)
    await until_prompt(runner, v2, "tool_confirm_prompt")
    prompt = await prompt_row(session_factory, conv.id)
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    new = datetime.now(UTC).isoformat()
    async with session_factory() as s:
        blob = await turn_secrets._seal(
            s,
            [
                TurnSecret(1, "OLDVALUE-1", "sign_in", "x", None, "c1", old),
                TurnSecret(2, "FRESHVALUE-2", "sign_in", "x", None, "c2", new),
            ],
            user.id,
        )
        await s.execute(
            text("UPDATE messages SET secret_answers = :b WHERE id = :i"),
            {"b": blob, "i": prompt.id},
        )
        await s.commit()
    del Message
    return stack, user, conv, prompt


@pytest.mark.asyncio
async def test_expire_does_not_write_back_a_value_cleared_meanwhile(session_factory, runner):
    stack, user, conv, prompt = await _paused_with_two_values(session_factory, runner)
    real_open = turn_secrets._open
    state = {"done": False}

    async def racing_open(db, blob, owner):
        if not state["done"]:
            state["done"] = True
            await turn_secrets.clear(prompt.id)  # the turn ends right now
        return await real_open(db, blob, owner)

    try:
        with patch.object(turn_secrets, "_open", racing_open):
            await turn_secrets.expire()
        row = await prompt_row(session_factory, conv.id)
        assert row.secret_answers is None
        await finish(runner)
    finally:
        stack.close()


@pytest.mark.asyncio
async def test_expire_does_not_overwrite_a_newer_seal(session_factory, runner):
    stack, user, conv, prompt = await _paused_with_two_values(session_factory, runner)
    real_open = turn_secrets._open
    state = {"done": False}

    async def racing_open(db, blob, owner):
        if not state["done"]:
            state["done"] = True
            async with session_factory() as s:  # another answer seals a third value meanwhile
                await turn_secrets.seal_in(
                    s,
                    conv.id,
                    prompt.id,
                    user.id,
                    value="THIRDVALUE-3",
                    tool="sign_in",
                    server_id="x",
                    origin=None,
                    call_id="c3",
                )
                await s.commit()
        return await real_open(db, blob, owner)

    try:
        with patch.object(turn_secrets, "_open", racing_open):
            await turn_secrets.expire()
        held = await turn_secrets.read(conv.id, prompt.id, user.id)
        assert "THIRDVALUE-3" in [s.value for s in held.values()]
        await finish(runner)
    finally:
        stack.close()


# --- a workspace update that offers exec marks its live sessions ------------------------------


@pytest.mark.asyncio
async def test_an_update_that_offers_exec_again_marks_the_live_sessions(session_factory, runner):
    world, user, conv = await secret_world(session_factory)
    await _secret_turn(runner, session_factory, user, conv, SignsIn(), world)
    async with session_factory() as s:
        admin = await make_user(s, is_admin=True)
        await s.commit()
    env_id = world.environment.id

    async def flags():
        async with session_factory() as s:
            return list(
                (
                    await s.execute(
                        text(
                            "SELECT offered_model_code FROM environment_sessions "
                            "WHERE environment_id = :e AND status <> 'ended'"
                        ),
                        {"e": env_id},
                    )
                ).scalars()
            )

    assert await flags() == [False]
    # Exec on is refused while a tool takes a secret; dropping the secret tool is what offers it.
    await environments_svc.update_execution_environment(
        make_actor(admin),
        env_id,
        ExecutionEnvironmentPatch(exec_tool_enabled=True, tools=[plain_sign_in()]),
    )
    assert await flags() == [True]
