"""A typed secret reaches a declared tool of a REAL sandbox on its stdin and nowhere else, on a real
Docker daemon: the tool reads the value from stdin, and while it runs
* a process of ANOTHER uid in the same sandbox cannot find the value in any ``/proc/*/cmdline``
  (the one place another uid can read; its environment and ``/work`` are closed to it anyway);
* the sandbox's OWN uid, which can read the tool's environment, ``/work`` and ``/tmp``, finds the
  value in none of them. That probe first proves it could read the tool's environment and both
  directories, so a probe that read nothing fails instead of passing.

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
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.services import turn_secrets
from backend.tests.fixtures.environment_sessions import make_conversation
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    ensure_model_id,
    make_persona,
)
from backend.tests.fixtures.runners import use_fake_runner
from backend.tests.fixtures.secret_docker_tool import (
    _OTHER_UID,
    _OWN_MARKERS,
    _OWN_PROBE,
    _OWN_UID,
    _PROBE,
    _TOOL_RUNNING,
    ORIGIN,
    PASSWORD,
    _sign_in,
)
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_environment_jobs_docker import (  # noqa: F401 - fixtures
    _run_jobs,
    cleanup,
    db,
    docker,
    runner,
)
from backend.tests.integration.test_user_personas_service import make_user


async def _exec_in(container, command: str, user: str) -> str:
    execution = await container.exec(cmd=["sh", "-c", command], user=user, stdout=True, stderr=True)
    chunks: list[bytes] = []
    async with execution.start(detach=False) as stream:
        while (message := await stream.read_out()) is not None:
            chunks.append(message.data)
    return b"".join(chunks).decode(errors="replace")


async def _probe_while_the_tool_runs(
    client, environment_id: str, call: asyncio.Future
) -> tuple[str, str]:
    """Wait until the tool's command runs in the environment's sandbox, then run both probes in it:
    as another uid, and as the sandbox's own uid. Their outputs. A call that failed meanwhile
    raises its own exception here, instead of a timeout."""
    for _ in range(120):
        if call.done():
            call.result()  # raises what went wrong
            raise AssertionError("the call ended before the tool was seen running")
        containers = await client.containers.list(
            filters={"label": [f"collhive.environment_id={environment_id}"]}
        )
        if containers:
            running = await _exec_in(containers[0], _TOOL_RUNNING, "root")
            if running.strip() not in ("", "0"):
                other = await _exec_in(containers[0], _PROBE, _OTHER_UID)
                own = await _exec_in(containers[0], _OWN_PROBE, _OWN_UID)
                return other, own
        await asyncio.sleep(0.25)
    raise AssertionError("the tool never started in the sandbox")


@pytest.mark.asyncio
async def test_the_tool_reads_the_value_on_stdin_and_no_uid_can_find_it(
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
            # The tool is alive for a few seconds: look from another uid and from its own meanwhile.
            other_probe, own_probe = await _probe_while_the_tool_runs(
                docker, str(environment.id), call
            )
            await call
    finally:
        turn_gathered.reset(token)

    # Another uid found the value in no command line (only its marker came back).
    assert other_probe.strip() == "probe-done", other_probe
    # The sandbox's own uid could read the tool's environment, /work and /tmp (every marker is
    # there) and found the value in none of them (nothing else, no file name, was printed).
    assert set(own_probe.split()) == _OWN_MARKERS, own_probe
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
