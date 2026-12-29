"""A workspace that takes secrets (a declared tool has a secret input): it offers no
model-written code, and the typed value reaches the tool on stdin only.

Committed worlds on real connections (the harness of ``test_environment_sessions_persona``) with
the fake sandbox runner. Covered: a save or an import that turns the command tool on is refused
with the rule; the manifest has no ``exec`` and no ``write_file``; ``save_helper`` and
``delete_helper`` refuse; the value goes to the runner as one stdin document and nowhere else
(not argv, not the arguments the audit holds, not what the model reads back); a tampered row that
offers ``exec`` never gets a secret.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from sqlalchemy import select
from sqlalchemy import text as sql_text

from backend.agents.resume import SecretTool, TurnGathered, turn_gathered
from backend.builtin_tools.base import BuiltinToolContext
from backend.builtin_tools.environment_helpers import delete_helper, save_helper
from backend.builtin_tools.errors import BuiltinToolError
from backend.db.models.governance import AuditToolCallStep
from backend.sandbox_runner.schemas import ExecResponse
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import execution_environments as environments_svc
from backend.services import turn_secrets
from backend.services._session import session as service_session
from backend.services.errors import ValidationError
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_environment_sessions_persona import (
    _call,
    _run,
    _script,
    _tool_returns,
    _truncate_after,  # noqa: F401 - autouse fixture
    _world,
)

PASSWORD = "hunter2-correct-horse"
ORIGIN = "https://example.com"


def sign_in_tool() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="sign_in",
        description="Sign in to the site",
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


async def seal_secret(w, tool: str = "sign_in") -> uuid.UUID:
    """A prompt row of the world's conversation holding one typed secret; returns its id."""
    async with w.maker() as s:
        prompt_id = (
            await s.execute(
                sql_text(
                    "INSERT INTO messages (id, conversation_id, sequence, role, content) "
                    "VALUES (gen_random_uuid(), :c, 1, 'user', '\\x00') RETURNING id"
                ),
                {"c": w.conversation_id},
            )
        ).scalar_one()
        number = await turn_secrets.seal_in(
            s,
            w.conversation_id,
            prompt_id,
            w.user.id,
            value=PASSWORD,
            tool=tool,
            server_id=str(w.env.id),
            origin=ORIGIN,
            call_id="call-1",
        )
        assert number == 1
        await s.commit()
    return prompt_id


def gathered(w, prompt_id: uuid.UUID) -> TurnGathered:
    return TurnGathered(
        conversation_id=w.conversation_id,
        prompt_id=prompt_id,
        secret_tools={
            "sign_in": SecretTool(
                model_name="sign_in",
                tool="sign_in",
                server_id=w.env.id,
                server_name="Python sandbox",
                inputs=("password",),
            )
        },
    )


async def secret_world(**values: Any):
    return await _world(exec_tool_enabled=False, tools=[sign_in_tool()], **values)


# --- the rule on save and import ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_workspace_that_takes_secrets_cannot_be_created_with_the_command_tool_on():
    with pytest.raises(ValidationError) as caught:
        await _world(exec_tool_enabled=True, tools=[sign_in_tool()])
    assert str(caught.value) == "This workspace takes secrets, so the command tool must stay off."
    assert caught.value.detail["code"] == "workspace_takes_secrets"
    assert caught.value.detail["field"] == "exec_tool_enabled"


@pytest.mark.asyncio
async def test_turning_the_command_tool_on_or_adding_a_secret_tool_is_refused_on_update():
    w = await secret_world()
    try:
        admin = make_actor(w.user, is_admin=True)
        with pytest.raises(ValidationError, match="must stay off"):
            await environments_svc.update_execution_environment(
                admin, w.env.id, ExecutionEnvironmentPatch(exec_tool_enabled=True)
            )
        # The other way: a workspace with exec on that gains a secret tool.
        plain = await environments_svc.create_execution_environment(
            admin,
            ExecutionEnvironmentCreate(
                display_name="Plain", exec_tool_enabled=True, tools=[], idle_timeout_seconds=600
            ),
        )
        with pytest.raises(ValidationError, match="must stay off"):
            await environments_svc.update_execution_environment(
                admin, plain.id, ExecutionEnvironmentPatch(tools=[sign_in_tool()])
            )
        # Switching exec off in the same save is allowed.
        saved = await environments_svc.update_execution_environment(
            admin,
            plain.id,
            ExecutionEnvironmentPatch(exec_tool_enabled=False, tools=[sign_in_tool()]),
        )
        assert saved.exec_tool_enabled is False
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_the_manifest_has_no_exec_and_no_write_file_and_the_model_is_not_offered_them():
    w = await secret_world()
    try:
        assert w.env.manifest_tool_names == [
            "session_start",
            "session_end",
            "sign_in",
            "read_file",
            "import_attachment",
        ]
        model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
        await _run(w, model)
        offered = {t.name for t in seen[0][1].function_tools}
        assert offered == set(w.env.manifest_tool_names)
    finally:
        await w.engine.dispose()


# --- helpers ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_helper_and_delete_helper_refuse_for_it():
    w = await secret_world()
    try:
        ctx = BuiltinToolContext(
            user_id=w.user.id, settings=None, collector=None, persona_id=w.persona.id
        )
        for handler, arguments in (
            (save_helper, {"name": "a.py", "description": "d", "content": "print(1)"}),
            (delete_helper, {"name": "a.py"}),
        ):
            with pytest.raises(BuiltinToolError, match="Helpers are off in this workspace"):
                await handler(ctx, arguments)
    finally:
        await w.engine.dispose()


# --- delivery on stdin --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_value_reaches_the_runner_on_stdin_only_and_never_the_model_or_the_audit():
    w = await secret_world()
    try:
        prompt_id = await seal_secret(w)
        w.runner.exec_result = lambda argv: ExecResponse(
            outcome="completed", exit_code=0, stdout=f"welcome, {PASSWORD}\n", stderr=""
        )
        model, seen = _script(
            _call("sign_in", user="ada", password="secret:1"),
            ModelResponse(parts=[TextPart("signed in")]),
        )
        token = turn_gathered.set(gathered(w, prompt_id))
        try:
            await _run(w, model)
        finally:
            turn_gathered.reset(token)

        [(_, argv, _)] = [e for e in w.runner.execs if e[1][:1] == ["login"]]
        assert argv == ["login", "ada"]  # no secret in argv
        [stdin] = [s for s in w.runner.exec_stdins if s is not None]
        assert json.loads(stdin) == {
            "collhive_stdin": 1,
            "inputs": {"password": {"value": PASSWORD, "origin": ORIGIN}},
        }
        # Not in the argv of any command, and not in what the model read back.
        assert all(PASSWORD not in " ".join(a) for _, a, _ in w.runner.execs)
        returned = json.dumps(_tool_returns(seen[1][0]))
        assert PASSWORD not in returned and "[secret]" in returned
        # Not in the model's own messages, nor the audit's arguments or result summary.
        assert PASSWORD not in json.dumps([repr(m) for m in seen[1][0]])
        async with w.maker() as s:
            steps = (await s.execute(select(AuditToolCallStep))).scalars().all()
        assert steps and all(PASSWORD not in json.dumps(st.arguments or {}) for st in steps)
        assert all(PASSWORD not in (st.response_summary or "") for st in steps)
        [step] = [st for st in steps if st.mcp_tool == "sign_in"]
        assert step.arguments["password"] == "secret:1"
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_tampered_row_that_offers_exec_never_gets_a_secret_and_the_call_is_refused():
    w = await secret_world()
    try:
        prompt_id = await seal_secret(w)
        async with service_session() as db:
            await db.execute(sql_text("UPDATE execution_environments SET exec_tool_enabled = true"))
            await db.commit()
        model, seen = _script(
            _call("sign_in", user="ada", password="secret:1"),
            ModelResponse(parts=[TextPart("refused")]),
        )
        token = turn_gathered.set(gathered(w, prompt_id))
        try:
            await _run(w, model)
        finally:
            turn_gathered.reset(token)
        assert [s for s in w.runner.exec_stdins if s is not None] == []
        assert all(PASSWORD not in " ".join(a) for _, a, _ in w.runner.execs)
        assert "turn the command tool off" in json.dumps(_tool_returns(seen[1][0]))
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_exec_and_write_file_are_refused_in_a_workspace_that_takes_secrets():
    w = await secret_world()
    try:
        model, seen = _script(
            _call("exec", command="id"),
            _call("write_file", path="a.txt", content="x"),
            ModelResponse(parts=[TextPart("done")]),
        )
        await _run(w, model)
        assert [e for e in w.runner.execs if e[1][:1] == ["/bin/sh"]] == []
    finally:
        await w.engine.dispose()
