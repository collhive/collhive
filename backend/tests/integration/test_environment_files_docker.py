"""Files in and out of a REAL sandbox, end to end on
a real Docker daemon: an attachment is copied into ``/work/in``, a declared
tool copies it to ``/work/out`` (and leaves a symlink, a subdirectory and a
hidden file there), the reply carries the delivered file, the runner moved it
to ``/work/out/.delivered``, and the download read returns the same bytes.

Skips cleanly without a reachable daemon (the module's own check). The
images it builds are removed at the end.
"""

from __future__ import annotations

import os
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
from backend.conversations.attachments import AttachmentRef
from backend.db.models.conversations import MessageAttachment
from backend.environments.context import (
    OutputCollector,
    SessionOwner,
    output_collector,
    session_owner,
)
from backend.schemas.execution_environments import EnvironmentToolSpec, ExecutionEnvironmentCreate
from backend.services import _conversations_persistence as persistence
from backend.services import conversations as conversations_svc
from backend.services.environment_files import persist_delivered_files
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

_PRODUCE = (
    "mkdir -p /work/out/sub && cp /work/in/part.dxf /work/out/copy.dxf "
    "&& echo hidden > /work/out/.secret && echo nested > /work/out/sub/deep.txt "
    "&& ln -s /etc/hostname /work/out/outside-link && ln -s /work/in/part.dxf /work/out/inside-link"
)


def _produce() -> EnvironmentToolSpec:
    return EnvironmentToolSpec(
        name="produce",
        description="Copy the drawing to the output directory",
        input_schema={"type": "object", "properties": {}},
        argv_template=["sh", "-c", _PRODUCE],
    )


@pytest.mark.asyncio
async def test_an_attachment_goes_in_a_file_comes_out_and_the_download_returns_the_same_bytes(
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
            tools=[_produce()],
        ),
    )
    cleanup.append(str(environment.id))
    assert await _run_jobs(runner) == 1

    user = await make_user(db)
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, environment.id, None)
    conversation = await make_conversation(db, user.id)

    # A multi-chunk binary drawing (the runner reads in 1 MiB chunks).
    drawing = b"  0\nSECTION\n" + os.urandom(2_500_000) + b"\x00EOF"
    message = await persistence.persist_user_message(db, conversation, "convert this")
    [stored] = await persistence.persist_message_attachments(
        db, message, [(drawing, "application/dxf", "part.dxf")], user.id
    )
    ref = AttachmentRef(
        index=0,
        media_type="application/dxf",
        data=b"",
        filename="part.dxf",
        attachment_id=stored.id,
        data_available=False,
        byte_size=len(drawing),
        sandbox_only=True,
    )

    responses = [
        ModelResponse(parts=[ToolCallPart("produce", {})]),
        ModelResponse(
            parts=[
                ToolCallPart(
                    "exec", {"command": "ls -A /work/out; echo; find /work/out/.delivered -type f"}
                )
            ]
        ),
        ModelResponse(parts=[ToolCallPart("read_file", {"path": "in/part.dxf"})]),
        ModelResponse(parts=[TextPart("Here is your copy.")]),
    ]
    seen: list[list[ModelMessage]] = []

    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        return responses[len(seen) - 1]

    async def _resolve(model_id, _db):
        return FunctionModel(fn)

    collector = OutputCollector()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        use_fake_runner(runner),
        session_owner(SessionOwner(conversation_id=conversation.id)),
        output_collector(collector),
    ):
        await PersonaSubagent(persona.id, None).run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="convert my drawing",
            db=db,
            attachment_refs=[ref],
        )

    returns: list[Any] = [
        part.content
        for m in seen[-1]
        if isinstance(m, ModelRequest)
        for part in m.parts
        if isinstance(part, ToolReturnPart)
    ]
    produced, listing, read_in = returns
    # Copied in before the tool ran, named in the result.
    assert "Copied into /work/in: /work/in/part.dxf (2.4 MB)" in produced["note"]
    assert produced["exit_code"] == 0, produced
    # Delivered out: only the regular, visible-or-hidden FILE directly in /work/out;
    # never the subdirectory's file, nor either symlink.
    assert {d["name"] for d in produced["delivered"]} == {"copy.dxf", ".secret"}
    assert "Delivered to the user with your answer:" in produced["note"]
    by_name = {f.name: f for f in collector.files}
    assert set(by_name) == {"copy.dxf", ".secret"}
    assert by_name["copy.dxf"].data == drawing  # the same bytes, through the real runner
    # Sniffed from the bytes (random binary after a text head: not text).
    assert by_name["copy.dxf"].media_type == "application/octet-stream"
    # The runner moved the delivered files away: /work/out holds only what was not collected.
    out_part, delivered_part = listing["stdout"].split("\n\n", 1)
    # each delivery sits in a directory of its own: .delivered/<id>/<name>
    assert "/work/out/.delivered/" in delivered_part
    assert delivered_part.count("/copy.dxf") == 1 and delivered_part.count("/.secret") == 1
    assert "copy.dxf" not in out_part and ".secret" not in out_part
    assert "sub" in out_part and "outside-link" in out_part and "inside-link" in out_part
    # The input is still there, byte for byte (read_file shows its text head).
    assert read_in["size_bytes"] == len(drawing)

    # Stored with the reply, then downloaded by its owner: the same bytes again.
    reply = await persistence.persist_assistant_message(db, conversation, "Here is your copy.")
    metas = await persist_delivered_files(
        message_id=reply.id,
        user_id=user.id,
        files=[(f.data, f.media_type, f.name) for f in collector.files],
    )
    copy_meta = next(m for m in metas if m.filename == "copy.dxf")
    download = await conversations_svc.read_attachment_for_download(
        user.id, conversation.id, copy_meta.attachment_id
    )
    assert download.data == drawing
    row = (
        await db.execute(
            select(MessageAttachment).where(MessageAttachment.id == copy_meta.attachment_id)
        )
    ).scalar_one()
    assert row.origin == "sandbox_output" and row.message_id == reply.id
