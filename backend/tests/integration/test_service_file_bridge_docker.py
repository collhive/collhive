# ruff: noqa: F811 - the shared fixtures are imported by name
"""The file bridge on REAL service images and a REAL Docker daemon.

The same stack as ``test_service_dispatch_docker.py`` - the real orchestrator
building the image and extracting the tools, the real runner app on a real
daemon, each call run by the real shim as a throwaway uid - for a Python and a
Node service that READ a conversation's attachment (its token as the argument,
its bytes on stdin) and SEND files back (delivered into the turn's collector as
chat attachments). A file well past the runner's old 4 MiB body cap and 1 MiB
output cap goes both ways, so the caps raised for the files' allowance are real.

Skips cleanly - the whole module, one reason - when no Docker daemon is
reachable or the base image is absent and cannot be pulled.
"""

from __future__ import annotations

import json
import uuid

import pytest

from backend import orchestrator
from backend.constants import SERVICE_CALL_FILES_MAX_BYTES
from backend.conversations.attachments import AttachmentRef
from backend.db.models.conversations import Conversation
from backend.environments.context import (
    OutputCollector,
    SessionOwner,
    output_collector,
    session_owner,
)
from backend.environments.service_manifest import service_manifest
from backend.schemas.tool_services import ServiceCreate
from backend.services import tool_services as svc
from backend.services._conversations_persistence import (
    persist_message_attachments,
    persist_user_message,
)
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.fixtures.service_calls import ServiceWorld, drive
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_execution_environments import _llm_model
from backend.tests.integration.test_service_dispatch_docker import (  # noqa: F401 - fixtures
    _containers_of,
    _no_admin_audit_writes,
    _trace,
    cleanup,
    db,
    docker,
    runner,
)
from backend.tests.integration.test_user_personas_service import make_user

PYTHON_SOURCE = '''
from collhive import tool, ToolError, Attachment

@tool
def stash(context, file: Attachment, label: str):
    """Read a file, then send back a copy of it and a receipt.

    Args:
        file: The file to stash.
        label: What to call it.
    """
    data = context.read_file(file)
    info = context.file_info(file)
    context.send_file("copy-" + info["name"], data)
    context.send_file("receipt.txt", f"{label}: {len(data)} bytes".encode(), "text/plain")
    context.log("stashed " + str(len(data)))
    return {"bytes": len(data), "name": info["name"], "type": info["content_type"]}

@tool
def peek(context, ref: str):
    """Read a file by a reference the tool was not given."""
    return len(context.read_file(ref))
'''

NODE_SOURCE = """
import { tool, ToolError, attachment } from "collhive";

export const stash = tool(
  { description: "Read a file, then send back a copy of it and a receipt.",
    parameters: { file: attachment("The file to stash."), label: { type: "string" } } },
  async (context, { file, label }) => {
    const data = context.readFile(file);
    const info = context.fileInfo(file);
    context.sendFile("copy-" + info.name, data);
    context.sendFile("receipt.txt", Buffer.from(`${label}: ${data.length} bytes`), "text/plain");
    context.log("stashed " + data.length);
    return { bytes: data.length, name: info.name, type: info.contentType };
  },
);

export const peek = tool(
  { description: "Read a file by a reference the tool was not given.",
    parameters: { ref: { type: "string" } } },
  async (context, { ref }) => context.readFile(ref).length,
);
"""

TOKEN = "<attachment:0>"


async def _world(db, runner, cleanup, runtime: str) -> ServiceWorld:
    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_service(
        admin,
        ServiceCreate(
            display_name=f"Files {runtime} {uuid.uuid4().hex[:6]}",
            runtime=runtime,
            source=PYTHON_SOURCE if runtime == "python" else NODE_SOURCE,
        ),
    )
    cleanup.append(str(created.id))
    while await orchestrator.run_once(lambda *_: runner):
        pass  # the image build, then the tool extraction
    got = await svc.get_service(created.id)
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    assert {t.name for t in got.tools} == {"stash", "peek"}
    got = await svc.publish_revision(admin, created.id, got.draft_revision.id)
    user = await make_user(db)
    persona = await make_persona(db, model_id=(await _llm_model(db)).id)
    await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, created.id, None)
    return ServiceWorld(admin, got, user, persona, runner, None)  # type: ignore[arg-type]


async def _attached(db, user, data: bytes, name: str, media_type="application/octet-stream"):
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    message = await persist_user_message(db, conv, "here is a file")
    (att,) = await persist_message_attachments(db, message, [(data, media_type, name)], user.id)
    ref = AttachmentRef(
        index=0,
        media_type=media_type,
        data=data,
        filename=name,
        attachment_id=att.id,
        data_available=True,
        byte_size=len(data),
    )
    return conv, ref


def _pattern(size: int) -> bytes:
    """Bytes that are not valid text and differ along the way (a truncation or a
    re-encoding would show)."""
    block = bytes(range(256))
    return (block * (size // 256 + 1))[:size]


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["python", "node"])
async def test_a_real_service_reads_an_attachment_and_sends_files_back(
    db, runner, docker, cleanup, runtime
):
    world = await _world(db, runner, cleanup, runtime)
    # The marker is stored with the tool and stripped from what the model reads.
    stored = {t.name: t for t in world.service.tools}
    prop = stored["stash"].input_schema["properties"]["file"]
    assert prop["x-collhive-attachment"] is True and "<attachment:N>" in prop["description"]
    shown = service_manifest([t.model_dump() for t in world.service.tools])["tools"]
    shown_schema = next(t for t in shown if t["name"] == "stash")["inputSchema"]
    assert "x-collhive-attachment" not in json.dumps(shown_schema)

    data = _pattern(3 * 1024 * 1024 + 17)  # above the runner's old body and output caps
    conv, ref = await _attached(db, world.user, data, "blob.bin")
    collector = OutputCollector()
    audit_event_id = uuid.uuid4()
    with session_owner(SessionOwner(conversation_id=conv.id)), output_collector(collector):
        result = await drive(
            world,
            db,
            {"file": TOKEN, "label": "backup"},
            tool="stash",
            audit_event_id=audit_event_id,
            attachment_refs=[ref],
        )

    assert result["result"] == {
        "bytes": len(data),
        "name": "blob.bin",
        "type": "application/octet-stream",
    }
    assert [(f.name, f.size) for f in collector.files] == [
        ("copy-blob.bin", len(data)),
        ("receipt.txt", len(f"backup: {len(data)} bytes")),
    ]
    assert collector.files[0].data == data, "the bytes came back exactly"
    assert collector.files[1].data == f"backup: {len(data)} bytes".encode()
    assert collector.files[1].media_type == "text/plain"
    assert [f["name"] for f in result["delivered_files"]] == ["copy-blob.bin", "receipt.txt"]

    # Names and sizes in the trace; no bytes, and the author's log line has a count only.
    await drain_pending_writes()
    recorded = json.dumps([r.payload for r in await _trace(db, audit_event_id)])
    assert "copy-blob.bin" in recorded and TOKEN in recorded
    assert "AAECAwQFBgcICQ" not in recorded  # base64 of the pattern's first bytes
    (call_row,) = [r for r in await _trace(db, audit_event_id) if r.event_type == "service_call"]
    assert call_row.payload["files_read"] == [
        {"token": TOKEN, "name": "blob.bin", "size": len(data)}
    ]
    assert [f["name"] for f in call_row.payload["files_sent"]] == ["copy-blob.bin", "receipt.txt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["python", "node"])
async def test_a_file_at_the_calls_limit_goes_both_ways_and_one_over_is_refused(
    db, runner, docker, cleanup, runtime
):
    # Under the per-call memory limit and, for Node, the run shim's report buffer.
    world = await _world(db, runner, cleanup, runtime)
    # Read and send the most one call may: the limit itself is allowed. Its copy
    # takes the turn's budget (64 MiB), so the collector is fresh.
    at_limit = _pattern(SERVICE_CALL_FILES_MAX_BYTES - 64)  # the receipt rides along
    conv, ref = await _attached(db, world.user, at_limit, "big.bin")
    collector = OutputCollector()
    with session_owner(SessionOwner(conversation_id=conv.id)), output_collector(collector):
        result = await drive(
            world, db, {"file": TOKEN, "label": "x"}, tool="stash", attachment_refs=[ref]
        )
    assert result["result"]["bytes"] == len(at_limit)
    assert collector.files[0].data == at_limit

    over = _pattern(SERVICE_CALL_FILES_MAX_BYTES + 1)
    conv2, ref2 = await _attached(db, world.user, over, "huge.bin")
    from pydantic_ai import ModelRetry

    with session_owner(SessionOwner(conversation_id=conv2.id)), output_collector(OutputCollector()):
        with pytest.raises(ModelRetry, match="huge.bin"):
            await drive(
                world, db, {"file": TOKEN, "label": "x"}, tool="stash", attachment_refs=[ref2]
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["python", "node"])
async def test_a_service_cannot_read_a_file_it_was_not_passed(db, runner, docker, cleanup, runtime):
    from pydantic_ai import ModelRetry

    world = await _world(db, runner, cleanup, runtime)
    with pytest.raises(ModelRetry) as refused:
        await drive(world, db, {"ref": "<attachment:4>"}, tool="peek")
    # The token has no attachment behind it: refused before any container starts.
    assert "No attachments were provided" in str(refused.value)
    assert await _containers_of(docker, world.service.id) == []
    # A plain string reaches the service, which cannot read it: its own clear error.
    from backend.environments.service_dispatch import ServiceCallError

    with pytest.raises((ServiceCallError, ModelRetry)) as unread:
        await drive(world, db, {"ref": "/etc/passwd"}, tool="peek")
    assert "/etc/passwd" in str(unread.value) and "not a file passed to this call" in str(
        unread.value
    )
