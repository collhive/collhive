"""A typed secret reaches a declared tool of a REAL sandbox on its stdin and nowhere else, on a real
Docker daemon: the tool reads the value from stdin, and while it runs a process of ANOTHER uid in
the same sandbox cannot find the value in any ``/proc/*/cmdline``, ``/proc/*/environ`` or ``/work``.

Skips cleanly without a reachable daemon (the check of ``test_environment_jobs_docker``); CI
runs it. The images it builds are removed at the end.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any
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
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text as sql_text

import backend.services.execution_environments as svc
from backend.agents.groups.base import PersonaSubagent
from backend.agents.resume import SecretTool, TurnGathered, turn_gathered
from backend.environments.context import SessionOwner, session_owner
from backend.schemas.execution_environments import EnvironmentToolSpec, ExecutionEnvironmentCreate
from backend.services import turn_secrets
from backend.tests.fixtures.environment_sessions import make_conversation
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    ensure_model_id,
    make_persona,
)
from backend.tests.fixtures.runners import use_fake_runner
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_environment_jobs_docker import (  # noqa: F401 - fixtures
    _run_jobs,
    cleanup,
    db,
    docker,
    runner,
)
from backend.tests.integration.test_user_personas_service import make_user

PASSWORD = "correct-horse-battery-staple-4711"
ORIGIN = "https://example.com"
# The tool reads its stdin document, reports only how long it was, and stays alive for a while so
# that another process of the sandbox can look for it.
_READ_STDIN = 'v=$(cat); echo "read ${#v} bytes"; sleep 8'
# What another uid looks for: the value in any process's command line or environment, and in /work.
_PROBE = (
    f'grep -l -a -F "{PASSWORD}" /proc/[0-9]*/cmdline /proc/[0-9]*/environ 2>/dev/null; '
    f'grep -r -l -a -F "{PASSWORD}" /work 2>/dev/null; echo probe-done'
)
_OTHER_UID = "23456:23456"


def _sign_in() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="sign_in",
        description="Sign in with the typed password",
        input_schema={
            "type": "object",
            "properties": {"password": {"type": "string", "x-collhive-secret": True}},
            "required": ["password"],
        },
        argv_template=["sh", "-c", _READ_STDIN],
        timeout_seconds=30,
    )


async def _exec_as_other_uid(client, environment_id: str) -> str:
    """Run the probe inside the environment's running sandbox as another uid; its output."""
    for _ in range(40):
        containers = await client.containers.list(
            filters={"label": [f"collhive.environment_id={environment_id}"]}
        )
        if containers:
            break
        await asyncio.sleep(0.25)
    else:
        raise AssertionError("the sandbox never started")
    container = containers[0]
    execution = await container.exec(
        cmd=["sh", "-c", _PROBE], user=_OTHER_UID, stdout=True, stderr=True
    )
    chunks: list[bytes] = []
    async with execution.start(detach=False) as stream:
        while (message := await stream.read_out()) is not None:
            chunks.append(message.data)
    return b"".join(chunks).decode(errors="replace")


@pytest.mark.asyncio
async def test_the_tool_reads_the_value_on_stdin_and_another_uid_cannot_find_it(
    db,  # noqa: F811 - the module's fixtures, imported above
    runner,  # noqa: F811
    docker,  # noqa: F811
    cleanup,  # noqa: F811
):
    admin = make_actor(await make_user(db, is_admin=True))
    environment = await svc.create_execution_environment(
        admin,
        ExecutionEnvironmentCreate(
            display_name=f"real {uuid.uuid4().hex[:6]}",
            packages=[],
            exec_tool_enabled=False,
            tools=[_sign_in()],
        ),
    )
    cleanup.append(str(environment.id))
    assert await _run_jobs(runner) == 1

    user = await make_user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, environment.id, None)
    conversation = await make_conversation(db, user.id)
    prompt_id = (
        await db.execute(
            sql_text(
                "INSERT INTO messages (id, conversation_id, sequence, role, content) "
                "VALUES (gen_random_uuid(), :c, 1, 'user', '\\x00') RETURNING id"
            ),
            {"c": conversation.id},
        )
    ).scalar_one()
    assert (
        await turn_secrets.seal_in(
            db,
            conversation.id,
            prompt_id,
            user.id,
            value=PASSWORD,
            tool="sign_in",
            server_id=str(environment.id),
            origin=ORIGIN,
            call_id="call-1",
        )
        == 1
    )

    responses = [
        ModelResponse(parts=[ToolCallPart("sign_in", {"password": "secret:1"})]),
        ModelResponse(parts=[TextPart("Signed in.")]),
    ]
    seen: list[list[ModelMessage]] = []

    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        return responses[len(seen) - 1]

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    token = turn_gathered.set(
        TurnGathered(
            conversation_id=conversation.id,
            prompt_id=prompt_id,
            secret_tools={
                "sign_in": SecretTool(
                    model_name="sign_in",
                    tool="sign_in",
                    server_id=environment.id,
                    server_name=environment.display_name,
                    inputs=("password",),
                )
            },
        )
    )
    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            use_fake_runner(runner),
            session_owner(SessionOwner(conversation_id=conversation.id)),
        ):
            call = asyncio.ensure_future(
                PersonaSubagent(persona.id, None).run(
                    user_id=user.id,
                    audit_event_id=uuid.uuid4(),
                    sequence=0,
                    message="sign in",
                    db=db,
                )
            )
            # The tool is alive for a few seconds: look from another uid while it is.
            probe = await _exec_as_other_uid(docker, str(environment.id))
            await call
    finally:
        turn_gathered.reset(token)

    # Nothing of the sandbox holds the value: the probe found no file and printed only its marker.
    assert probe.strip() == "probe-done", probe
    returns: list[Any] = [
        part.content
        for m in seen[-1]
        if isinstance(m, ModelRequest)
        for part in m.parts
        if isinstance(part, ToolReturnPart)
    ]
    [result] = returns
    # The tool read the whole document from stdin ({"collhive_stdin":1,"inputs":{...}}).
    document_size = len(
        json.dumps(
            {"collhive_stdin": 1, "inputs": {"password": {"value": PASSWORD, "origin": ORIGIN}}},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )
    assert result["exit_code"] == 0, result
    assert f"read {document_size} bytes" in result["stdout"]
    assert PASSWORD not in json.dumps(result)
