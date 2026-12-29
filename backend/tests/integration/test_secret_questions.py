# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""A secret question in ``ask_user`` (decisions 2026-12-29), end to end.

The real ``_process_turn`` (real Supervisor, PersonaSubagent and tool loop over pydantic-ai
``FunctionModel``s) run by the real ``InProcessTurnRunner`` - the harness of ``test_ask_user`` -
with a workspace that takes a secret behind the fake sandbox runner. Covered: the value reaches
the tool on stdin and appears in NO other record (the model's messages, tool results, the audit and
trace tables, every table of the database, every frame, the logs); it is sealed at rest, kept
across a tool-approval pause inside the turn, and cleared at every kind of turn end (answer, Stop,
expiry, housekeeping); and the refusals.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo
from sqlalchemy import text

from backend import orchestrator
from backend.agents.automation_ctx import automation_ceiling_ctx, consult_nested_ctx
from backend.agents.resume import SecretTool, TurnGathered, turn_gathered
from backend.api.chat_pauses import (
    answer_tool_confirm_question,
    answer_user_choice_question,
    stop_paused_turn,
)
from backend.builtin_tools.ask_user import SECRET_NO_TOOL_REFUSAL, SECRET_PROFILE_REFUSAL, ask_user
from backend.builtin_tools.errors import BuiltinToolError
from backend.constants import ASK_USER_SECRET_MAX_PER_TURN, TOOL_CONFIRM_EXPIRY_SECONDS
from backend.db.models.identity import User
from backend.db.models.security_profiles import SecurityProfile
from backend.sandbox_runner.schemas import ExecResponse
from backend.schemas.execution_environments import EnvironmentToolSpec, ExecutionEnvironmentCreate
from backend.services import builtin_tools as builtin_svc
from backend.services import execution_environments as environments_svc
from backend.services import security_profiles, turn_secrets
from backend.services._conversations_crypto import try_decrypt_message_content
from backend.services.actor import Actor
from backend.tests.fixtures.chat_queue import queue_runner, run_queued
from backend.tests.fixtures.environment_sessions import SessionRunner, use_runner
from backend.tests.fixtures.persona_access import attach_server, conversation_selecting
from backend.tests.fixtures.waits import idle
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_ask_user import _ctx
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
from backend.tests.integration.test_user_personas_service import make_user

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

PASSWORD = "Tr0ub4dor&3-correct-horse"
ORIGIN = "https://portal.example.com"
SECRET_ASK = {
    "question": "Please type your portal password.",
    "secret": {"label": "Portal password", "tool": "sign_in", "origin": ORIGIN},
}


def sign_in_tool() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="sign_in",
        description="Sign in to the portal",
        input_schema={
            "type": "object",
            "properties": {
                "user": {"type": "string", "maxLength": 80},
                "password": {"type": "string", "x-collhive-secret": True},
            },
            "required": ["user", "password"],
        },
        argv_template=["login", "{user}"],
        timeout_seconds=30,
    )


class SecretWorld:
    def __init__(self) -> None:
        self.runner = SessionRunner()
        self.runner.exec_result = lambda argv: ExecResponse(
            outcome="completed", exit_code=0, stdout=f"welcome back, {PASSWORD}\n", stderr=""
        )


async def secret_world(maker, *, ask_user_attached: bool = True):
    """A user connected to a persona that attaches ask_user, a plain server and a workspace whose
    tool takes a secret."""
    world = SecretWorld()
    async with maker() as s:
        w, persona = await _world(s, {"get_balance": _READ})
        if ask_user_attached:
            builtin = await builtin_svc.ensure_builtin_server(s)
            await attach_server(s, persona.id, builtin.id, ["ask_user"])
        admin = await make_user(s, is_admin=True)
        await s.commit()
    world.environment = await environments_svc.create_execution_environment(
        make_actor(admin),
        ExecutionEnvironmentCreate(
            display_name=f"Portal {uuid.uuid4().hex[:6]}",
            exec_tool_enabled=False,
            tools=[sign_in_tool()],
            idle_timeout_seconds=600,
        ),
    )
    while await orchestrator.run_once(lambda *_: world.runner):
        pass
    async with maker() as s:
        await attach_server(s, persona.id, world.environment.id, None)
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
    return world, w.user, conv


class SecretAsker:
    """A model that asks for the secret, then signs in with the placeholder it was given, then
    answers with everything it saw. Records every message it was shown."""

    def __init__(self, ask: dict | None = None) -> None:
        self.ask = ask if ask is not None else SECRET_ASK
        self.seen: list[str] = []
        self.placeholder: object = None

    def model(self):
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="tools-free")])
            self.seen.append(repr(messages))
            returns = {
                p.tool_name: p
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if isinstance(p, ToolReturnPart) and p.outcome != "retried"
            }
            if "sign_in" in returns:
                return ModelResponse(
                    parts=[TextPart(content=f"Signed in: {returns['sign_in'].content}")]
                )
            if "ask_user" in returns:
                answer = returns["ask_user"].content
                self.placeholder = answer.get("secret") if isinstance(answer, dict) else None
                if self.placeholder is None:
                    return ModelResponse(parts=[TextPart(content=f"No secret: {answer}")])
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="sign_in",
                            args={"user": "ada", "password": self.placeholder},
                        )
                    ]
                )
            return ModelResponse(parts=[ToolCallPart(tool_name="ask_user", args=self.ask)])

        return streamed(fn)


def patched(asker: SecretAsker, world: SecretWorld):
    async def _resolve(model_id, _db):
        return asker.model()

    return (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        use_runner(world.runner),
    )


async def until_prompt(runner, viewer, frame_type: str) -> dict:
    await until(lambda: viewer.of_type(frame_type) != [])
    await idle(runner)
    return viewer.of_type(frame_type)[-1]


def secret_reply(request_id: str, value: str | None = PASSWORD, *, declined: bool = False) -> dict:
    return {
        "type": "user_choice_reply",
        "request_id": request_id,
        "answer": [],
        "other_text": None,
        "declined": declined,
        **({"secret_value": value} if value is not None else {}),
    }


async def give_secret(runner, user, card: dict, viewer, value: str | None = PASSWORD, **kw) -> bool:
    took = await answer_user_choice_question(
        secret_reply(card["request_id"], value, **kw),
        runner=runner,
        user_id=user.id,
        origin=viewer,
    )
    if took:
        await run_queued(runner)
    return took


async def decide(runner, user, card: dict, viewer, approved: bool) -> bool:
    took = await answer_tool_confirm_question(
        {"type": "tool_confirm_reply", "request_id": card["request_id"], "approved": approved},
        runner=runner,
        user_id=user.id,
        origin=viewer,
    )
    if took:
        await run_queued(runner)
    return took


async def sealed_value(maker, user, conv_id) -> tuple[bytes | None, str | None]:
    """The prompt row's sealed secrets as stored, and as decrypted with the owner's key."""
    row = await prompt_row(maker, conv_id)
    blob = row.secret_answers
    if blob is None:
        return None, None
    async with maker() as s:
        return bytes(blob), await try_decrypt_message_content(s, bytes(blob), user.id)


async def every_record(maker) -> str:
    """Every row of every table of the database, as text (bytea as hex)."""
    async with maker() as s:
        names = (
            await s.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
                    "AND table_name <> 'alembic_version'"
                )
            )
        ).scalars()
        parts = []
        for name in list(names):
            rows = (await s.execute(text(f'SELECT t::text FROM "{name}" t'))).scalars()
            parts.extend(rows)
        # Every encrypted column (the checkpoint, the content, the answers...) as its plaintext
        # too: the value must be in none of them, opened with each owner's key.
        columns = (
            await s.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND data_type = 'bytea'"
                )
            )
        ).all()
        owners = list((await s.execute(text("SELECT id FROM users"))).scalars())
        for table, column in columns:
            if (table, column) == ("messages", "secret_answers"):
                continue  # the one place that holds the value, on purpose
            blobs = (
                await s.execute(
                    text(f'SELECT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL')
                )
            ).scalars()
            for blob in list(blobs):
                for owner in owners:
                    opened = await try_decrypt_message_content(s, bytes(blob), owner)
                    if opened is not None:
                        parts.append(opened)
    return "\n".join(parts)


def holds(haystack: str) -> bool:
    return PASSWORD in haystack or PASSWORD.encode().hex() in haystack


def all_frames(*viewers: Viewer) -> str:
    return json.dumps([f for v in viewers for f in v.frames], default=str)


# --- the value reaches the tool and appears nowhere else ---------------------------------------


@pytest.mark.asyncio
async def test_the_value_reaches_the_tool_on_stdin_and_appears_in_no_record(
    session_factory, runner, caplog
):
    caplog.set_level(logging.DEBUG)
    world, user, conv = await secret_world(session_factory)
    asked_viewer, asker = Viewer(), SecretAsker()
    p1, p2 = patched(asker, world)
    with p1, p2:
        start(runner, session_factory, user, conv.id, asked_viewer)
        card = await until_prompt(runner, asked_viewer, "user_choice_prompt")

        # The card names the secret and carries no value; the question is stored encrypted.
        assert card["secret"]["label"] == "Portal password"
        assert card["secret"]["origin"] == ORIGIN
        assert card["secret"]["tool"].endswith(" · sign_in")  # the workspace's name, then the tool
        assert card["options"] == [] and card["multiple"] is False
        assert (await sealed_value(session_factory, user, conv.id))[0] is None

        resumed = Viewer()
        assert await give_secret(runner, user, card, resumed)
        approval = await until_prompt(runner, resumed, "tool_confirm_prompt")

        # Sealed at rest, and kept across the approval pause inside the same turn.
        blob, opened = await sealed_value(session_factory, user, conv.id)
        assert blob is not None and PASSWORD.encode() not in blob
        assert opened is not None and PASSWORD in opened and ORIGIN in opened
        records_while_paused = await every_record(session_factory)
        assert not holds(records_while_paused)
        assert asker.placeholder == "secret:1"

        final = Viewer()
        assert await decide(runner, user, approval, final, True)
        await until(lambda: final.of_type("response") != [])
        await finish(runner)

    # The tool read the value from stdin, in one JSON document; nowhere in argv.
    [stdin] = [s for s in world.runner.exec_stdins if s is not None]
    assert json.loads(stdin) == {
        "collhive_stdin": 1,
        "inputs": {"password": {"value": PASSWORD, "origin": ORIGIN}},
    }
    assert all(PASSWORD not in " ".join(argv) for _, argv, _ in world.runner.execs)

    # The model read "secret:1" and a scrubbed result; never the value.
    assert not holds("\n".join(asker.seen))
    response = final.of_type("response")[0]
    assert "[secret]" in response["content"] and not holds(response["content"])
    assert response["user_choices"][0]["secret"] is True
    assert response["user_choices"][0]["label"] == "Portal password"
    assert "answer" not in response["user_choices"][0] or not response["user_choices"][0]["answer"]

    # Every frame of every viewer, the logs, and every row of every table.
    assert not holds(all_frames(asked_viewer, resumed, final))
    assert not holds(caplog.text)
    assert not holds(await every_record(session_factory))

    # Cleared when the turn ended.
    assert (await sealed_value(session_factory, user, conv.id))[0] is None
    row = await prompt_row(session_factory, conv.id)
    assert row.turn_status == "ended" and row.secret_answers is None


@pytest.mark.asyncio
async def test_a_skip_gives_the_model_declined_and_stores_nothing(session_factory, runner):
    world, user, conv = await secret_world(session_factory)
    viewer, asker = Viewer(), SecretAsker()
    p1, p2 = patched(asker, world)
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        card = await until_prompt(runner, viewer, "user_choice_prompt")
        resumed = Viewer()
        assert await give_secret(runner, user, card, resumed, None, declined=True)
        await until(lambda: resumed.of_type("response") != [])
        await finish(runner)
    assert "No secret: {'declined': True}" in resumed.of_type("response")[0]["content"]
    assert [s for s in world.runner.exec_stdins if s is not None] == []
    assert (await sealed_value(session_factory, user, conv.id))[0] is None


@pytest.mark.asyncio
async def test_a_value_that_is_empty_or_too_long_is_refused_and_the_question_stays_open(
    session_factory, runner
):
    world, user, conv = await secret_world(session_factory)
    viewer, asker = Viewer(), SecretAsker()
    p1, p2 = patched(asker, world)
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        card = await until_prompt(runner, viewer, "user_choice_prompt")
        for bad in ("", "x" * 1025, None):
            assert not await give_secret(runner, user, card, Viewer(), bad)
        assert (await prompt_row(session_factory, conv.id)).turn_status == "paused"
        await finish(runner)


# --- cleared at every kind of turn end ---------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_while_the_turn_waits_for_the_approval_clears_the_secret(
    session_factory, runner
):
    world, user, conv = await secret_world(session_factory)
    viewer, asker = Viewer(), SecretAsker()
    p1, p2 = patched(asker, world)
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        card = await until_prompt(runner, viewer, "user_choice_prompt")
        resumed = Viewer()
        assert await give_secret(runner, user, card, resumed)
        await until_prompt(runner, resumed, "tool_confirm_prompt")
        assert (await sealed_value(session_factory, user, conv.id))[0] is not None

        frames = await stop_paused_turn(
            runner, Actor(id=user.id, email=user.email, display_name="x", role="user"), conv.id
        )
        assert frames is not None
        await finish(runner)
    assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"
    assert (await sealed_value(session_factory, user, conv.id))[0] is None
    assert [s for s in world.runner.exec_stdins if s is not None] == []
    assert not holds(await every_record(session_factory))


@pytest.mark.asyncio
async def test_declining_the_approval_ends_the_turn_and_clears_the_secret(session_factory, runner):
    world, user, conv = await secret_world(session_factory)
    viewer, asker = Viewer(), SecretAsker()
    p1, p2 = patched(asker, world)
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        card = await until_prompt(runner, viewer, "user_choice_prompt")
        resumed = Viewer()
        assert await give_secret(runner, user, card, resumed)
        approval = await until_prompt(runner, resumed, "tool_confirm_prompt")
        final = Viewer()
        assert await decide(runner, user, approval, final, False)
        await until(lambda: final.of_type("response") != [])
        await finish(runner)
    assert [s for s in world.runner.exec_stdins if s is not None] == []
    assert (await sealed_value(session_factory, user, conv.id))[0] is None


@pytest.mark.asyncio
async def test_an_expired_approval_ends_the_turn_and_clears_the_secret(session_factory, runner):
    world, user, conv = await secret_world(session_factory)
    viewer, asker = Viewer(), SecretAsker()
    p1, p2 = patched(asker, world)
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        card = await until_prompt(runner, viewer, "user_choice_prompt")
        resumed = Viewer()
        assert await give_secret(runner, user, card, resumed)
        await until_prompt(runner, resumed, "tool_confirm_prompt")
        paused_at = (await prompt_row(session_factory, conv.id)).turn_paused_at
        later = paused_at + timedelta(seconds=TOOL_CONFIRM_EXPIRY_SECONDS + 60)
        sweeper = queue_runner(runner)
        assert await sweeper.sweep_expired_tool_confirms(later) >= 1
        await sweeper.claim_available()
        await finish(runner)
    assert (await sealed_value(session_factory, user, conv.id))[0] is None
    assert [s for s in world.runner.exec_stdins if s is not None] == []


@pytest.mark.asyncio
async def test_the_housekeeping_pass_clears_what_a_dead_turn_left(session_factory):
    async with session_factory() as s:
        w, persona = await _world(s, {"get_balance": _READ})
        conv = await conversation_selecting(s, w.user.id, persona.id)
        prompts = {}
        for status in ("ended", "running"):
            prompt_id = (
                await s.execute(
                    text(
                        "INSERT INTO messages (id, conversation_id, sequence, role, content, "
                        "turn_status) VALUES (gen_random_uuid(), :c, :n, 'user', '\\x00', :st) "
                        "RETURNING id"
                    ),
                    {"c": conv.id, "n": len(prompts) + 1, "st": status},
                )
            ).scalar_one()
            assert (
                await turn_secrets.seal_in(
                    s,
                    conv.id,
                    prompt_id,
                    w.user.id,
                    value=PASSWORD,
                    tool="sign_in",
                    server_id=str(uuid.uuid4()),
                    origin=None,
                    call_id="c",
                )
                == 1
            )
            prompts[status] = prompt_id
        await s.commit()
    # A turn that is still running keeps its secret; a turn that is over loses it.
    await turn_secrets.expire()
    async with session_factory() as s:
        held = {
            status: (
                await s.execute(
                    text("SELECT secret_answers IS NOT NULL FROM messages WHERE id = :i"),
                    {"i": pid},
                )
            ).scalar_one()
            for status, pid in prompts.items()
        }
    assert held == {"ended": False, "running": True}


# --- the refusals ------------------------------------------------------------------------------


def _secret_record(*, tools: bool = True, held: int = 0) -> TurnGathered:
    server = uuid.uuid4()
    return TurnGathered(
        can_pause=True,
        conversation_id=uuid.uuid4(),
        prompt_id=uuid.uuid4(),
        secret_tools=(
            {
                "sign_in": SecretTool(
                    model_name="sign_in",
                    tool="sign_in",
                    server_id=server,
                    server_name="Portal",
                    inputs=("password",),
                )
            }
            if tools
            else {}
        ),
    )


@pytest.mark.asyncio
async def test_a_secret_question_is_refused_without_a_secret_tool_or_for_another_tool():
    token = turn_gathered.set(_secret_record(tools=False))
    try:
        with pytest.raises(BuiltinToolError) as err:
            await ask_user(_ctx(), SECRET_ASK)
        assert str(err.value) == SECRET_NO_TOOL_REFUSAL
    finally:
        turn_gathered.reset(token)
    token = turn_gathered.set(_secret_record())
    try:
        with pytest.raises(BuiltinToolError, match="sign_in"):
            await ask_user(
                _ctx(), {"question": "q", "secret": {"label": "x", "tool": "get_balance"}}
            )
        with pytest.raises(BuiltinToolError):
            await ask_user(_ctx(), {**SECRET_ASK, "options": [{"label": "A"}, {"label": "B"}]})
    finally:
        turn_gathered.reset(token)


@pytest.mark.asyncio
async def test_a_secret_question_is_refused_in_automations_and_consults():
    token = turn_gathered.set(_secret_record())
    try:
        t1 = automation_ceiling_ctx.set("read_only")
        try:
            with pytest.raises(BuiltinToolError, match="Decide yourself"):
                await ask_user(_ctx(), SECRET_ASK)
        finally:
            automation_ceiling_ctx.reset(t1)
        t2 = consult_nested_ctx.set(True)
        try:
            with pytest.raises(BuiltinToolError):
                await ask_user(_ctx(), SECRET_ASK)
        finally:
            consult_nested_ctx.reset(t2)
    finally:
        turn_gathered.reset(token)


async def _profile(maker, *, allow: bool) -> uuid.UUID:
    async with maker() as s:
        profile = SecurityProfile(name=f"p-{uuid.uuid4().hex[:6]}", allow_secret_questions=allow)
        s.add(profile)
        await s.commit()
        return profile.id


@pytest.mark.asyncio
async def test_a_security_profile_that_forbids_secret_questions_refuses_them(session_factory):
    async with session_factory() as s:
        user = await make_user(s)
        other = await make_user(s)
        await s.commit()
    assert await security_profiles.allows_secret_questions(user.id) is True  # no profile
    off = await _profile(session_factory, allow=False)
    on = await _profile(session_factory, allow=True)
    async with session_factory() as s:
        (await s.get(User, user.id)).security_profile_id = off
        (await s.get(User, other.id)).security_profile_id = on
        await s.commit()
    assert await security_profiles.allows_secret_questions(user.id) is False
    assert await security_profiles.allows_secret_questions(other.id) is True

    token = turn_gathered.set(_secret_record())
    try:
        from backend.builtin_tools.base import BuiltinToolContext

        ctx = BuiltinToolContext(user_id=user.id, settings=None, collector=None)
        with pytest.raises(BuiltinToolError) as err:
            await ask_user(ctx, SECRET_ASK)
        assert str(err.value) == SECRET_PROFILE_REFUSAL
    finally:
        turn_gathered.reset(token)


@pytest.mark.asyncio
async def test_a_group_profile_that_forbids_secret_questions_applies_to_its_members(
    session_factory,
):
    off = await _profile(session_factory, allow=False)
    async with session_factory() as s:
        user = await make_user(s)
        group_id = (
            await s.execute(
                text(
                    "INSERT INTO groups (id, name, security_profile_id, profile_precedence) "
                    "VALUES (gen_random_uuid(), :n, :p, 1) RETURNING id"
                ),
                {"n": f"g-{uuid.uuid4().hex[:6]}", "p": off},
            )
        ).scalar_one()
        await s.execute(
            text(
                "INSERT INTO group_members (id, group_id, user_id) "
                "VALUES (gen_random_uuid(), :g, :u)"
            ),
            {"g": group_id, "u": user.id},
        )
        await s.commit()
    assert await security_profiles.allows_secret_questions(user.id) is False


@pytest.mark.asyncio
async def test_a_turn_holds_at_most_four_secrets(session_factory):
    async with session_factory() as s:
        w, persona = await _world(s, {"get_balance": _READ})
        conv = await conversation_selecting(s, w.user.id, persona.id)
        prompt_id = (
            await s.execute(
                text(
                    "INSERT INTO messages (id, conversation_id, sequence, role, content) "
                    "VALUES (gen_random_uuid(), :c, 1, 'user', '\\x00') RETURNING id"
                ),
                {"c": conv.id},
            )
        ).scalar_one()
        for number in range(ASK_USER_SECRET_MAX_PER_TURN):
            assert (
                await turn_secrets.seal_in(
                    s,
                    conv.id,
                    prompt_id,
                    w.user.id,
                    value=f"v{number}",
                    tool="sign_in",
                    server_id=str(uuid.uuid4()),
                    origin=None,
                    call_id=f"c{number}",
                )
                == number + 1
            )
        await s.commit()
    record = _secret_record()
    record.conversation_id, record.prompt_id = conv.id, prompt_id
    token = turn_gathered.set(record)
    try:
        from backend.builtin_tools.base import BuiltinToolContext

        ctx = BuiltinToolContext(user_id=w.user.id, settings=None, collector=None)
        with pytest.raises(BuiltinToolError, match="most there can be"):
            await ask_user(ctx, SECRET_ASK)
    finally:
        turn_gathered.reset(token)


# --- the profile switch: API, default, audit, the Studio Assistant's tools -----------------------


@pytest.mark.asyncio
async def test_the_profile_api_reads_creates_and_updates_the_switch_and_audits_it(session_factory):
    from sqlalchemy import select

    from backend.db.models.governance import AdminAction
    from backend.schemas.security_profiles import SecurityProfileCreate, SecurityProfileUpdate
    from backend.services import security_profiles as profiles_service
    from backend.services.errors import ValidationError
    from backend.telemetry.writer import drain_pending_writes

    async with session_factory() as s:
        admin = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(admin)
    created = await profiles_service.create_security_profile(
        actor, SecurityProfileCreate(name=f"P {uuid.uuid4().hex[:6]}")
    )
    assert created.allow_secret_questions is True  # the default: nothing changes
    off = await profiles_service.update_security_profile(
        actor, created.id, SecurityProfileUpdate(allow_secret_questions=False)
    )
    assert off.allow_secret_questions is False
    untouched = await profiles_service.update_security_profile(
        actor, created.id, SecurityProfileUpdate(description="x")
    )
    assert untouched.allow_secret_questions is False  # an update that omits it leaves it
    explicit = await profiles_service.create_security_profile(
        actor,
        SecurityProfileCreate(name=f"Q {uuid.uuid4().hex[:6]}", allow_secret_questions=False),
    )
    assert explicit.allow_secret_questions is False
    with pytest.raises(ValidationError):
        await profiles_service.update_security_profile(
            actor,
            created.id,
            SecurityProfileUpdate.model_validate({"allow_secret_questions": None}),
        )
    await drain_pending_writes()
    async with session_factory() as s:
        actions = (await s.execute(select(AdminAction))).scalars().all()
    assert any("allow_secret_questions" in str(a.confirmed_payload) for a in actions)


def test_the_admin_assistants_profile_tools_carry_the_switch():
    from backend.admin_agent.tools.registry import get_admin_tool

    for name in ("create_security_profile", "update_security_profile"):
        tool = get_admin_tool(name)
        assert "allow_secret_questions" in tool.input_model.model_fields
        assert "allow_secret_questions" in tool.description
