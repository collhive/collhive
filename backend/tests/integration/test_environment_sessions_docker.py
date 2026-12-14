"""Execution-environment sessions against a REAL Docker daemon.

A persona's turn, end to end, with only the model scripted: the
chokepoint dispatches the environment's tools through
``backend/environments/dispatch.py``, ``orchestrator.start_sandbox`` and the
real runner client over an ASGI transport into the REAL runner app, whose
``SandboxService`` holds a real Docker connection. The first call (a
declared tool) starts the session's container; ``exec`` runs in it; a file
written is read back; ``session_end`` removes the container.

The environment has no packages (its image is the base, labelled), so no
apt network is needed. Skips cleanly when no daemon is reachable or the
base image is unavailable (the module's own check). The images it
builds are removed at the end; the container is removed by the turn,
which the test asserts.
"""

from __future__ import annotations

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
from sqlalchemy import select

import backend.services.execution_environments as svc
from backend.agents.groups.base import PersonaSubagent
from backend.db.models.environments import EnvironmentSession
from backend.environments.context import SessionOwner, session_owner
from backend.schemas.execution_environments import EnvironmentToolSpec, ExecutionEnvironmentCreate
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
    _sandboxes_of,
    cleanup,
    db,
    docker,
    runner,
)
from backend.tests.integration.test_user_personas_service import make_user


def _say() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="say",
        description="Print a line",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "loud": {"type": "boolean"},
            },
            "required": ["text"],
        },
        argv_template=["printf", "%s|%s\\n", "{text}", {"when": "loud", "tokens": ["LOUD"]}],
        read_only=True,
    )


@pytest.mark.asyncio
async def test_a_turn_starts_a_session_runs_tools_and_files_and_session_end_removes_it(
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
            exec_tool_enabled=True,
            tools=[_say()],
        ),
    )
    cleanup.append(str(environment.id))
    assert await _run_jobs(runner) == 1  # the image (FROM the base, labelled)

    user = await make_user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, environment.id, None)
    conversation = await make_conversation(db, user.id)

    containers_during: list[int] = []
    responses = [
        ModelResponse(parts=[ToolCallPart("say", {"text": "hello world", "loud": True})]),
        ModelResponse(
            parts=[ToolCallPart("exec", {"command": "echo from-exec > made.txt; id -u; pwd"})]
        ),
        ModelResponse(
            parts=[ToolCallPart("write_file", {"path": "notes/a.txt", "content": "ünïcode ✓"})]
        ),
        ModelResponse(parts=[ToolCallPart("read_file", {"path": "notes/a.txt"})]),
        ModelResponse(parts=[ToolCallPart("read_file", {"path": "made.txt"})]),
        ModelResponse(parts=[ToolCallPart("session_end", {})]),
        ModelResponse(parts=[TextPart("all done")]),
    ]
    seen: list[list[ModelMessage]] = []

    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        if len(seen) == 6:  # before session_end: the session's container exists
            containers_during.append(len(await _sandboxes_of(docker, environment.id)))
        return responses[len(seen) - 1]

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        use_fake_runner(runner),
        session_owner(SessionOwner(conversation_id=conversation.id)),
    ):
        await PersonaSubagent(persona.id, None).run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="use the sandbox",
            db=db,
        )

    returns: list[Any] = [
        part.content
        for m in seen[-1]
        if isinstance(m, ModelRequest)
        for part in m.parts
        if isinstance(part, ToolReturnPart)
    ]
    say, exec_result, written, read_back, made, ended = returns
    assert say == {
        "exit_code": 0,
        "stdout": "hello world|LOUD\n",
        "stderr": "",
        "truncated": False,
        "timed_out": False,
    }
    assert exec_result["exit_code"] == 0
    assert exec_result["stdout"] == "65534\n/work\n"  # non-root, in /work
    assert written == {"path": "/work/notes/a.txt", "bytes_written": len("ünïcode ✓".encode())}
    assert read_back["content"] == "ünïcode ✓" and read_back["truncated"] is False
    assert made["content"] == "from-exec\n"
    assert ended == {"status": "ended", "environment": environment.display_name}

    assert containers_during == [1]
    assert await _sandboxes_of(docker, environment.id) == []  # session_end removed it
    row = (
        await db.execute(
            select(EnvironmentSession).where(EnvironmentSession.environment_id == environment.id)
        )
    ).scalar_one()
    await db.refresh(row)
    assert (row.status, row.ended_reason) == ("ended", "session_end")
    assert row.sandbox_id and len(row.sandbox_id) == 64
