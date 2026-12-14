"""Files through a persona's whole run: the
``Supervisor`` builds the attachment marker, the persona's run offers the
environment's tools through the tool-call chokepoint, and the files cross the
sandbox in both directions — with the model never receiving a sandbox-only
file's bytes, the audit log keeping the token, and no database transaction
open during any transfer.

Committed worlds on real connections (like ``test_environment_sessions_persona.py``,
whose world and helpers this reuses).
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
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from backend.agents.supervisor import Supervisor
from backend.conversations.attachments import AttachmentRef
from backend.db.constants import TraceEventType
from backend.db.models.conversations import Conversation, MessageAttachment
from backend.db.models.governance import AgentTraceEvent
from backend.environments.context import (
    OutputCollector,
    SessionOwner,
    output_collector,
    session_owner,
)
from backend.environments.dispatch import FILES_RULE_CHAT
from backend.sandbox_runner.schemas import ExecResponse
from backend.services import _conversations_persistence as persistence
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.environment_sessions import use_runner
from backend.tests.fixtures.prompt_capture import prompt_of
from backend.tests.integration.test_environment_sessions import ASYNC_URL
from backend.tests.integration.test_environment_sessions_persona import (  # noqa: F401
    _call,
    _script,
    _tool_returns,
    _truncate_after,
    _world,
)

DXF = b"  0\nSECTION\n  2\nHEADER\n  0\nENDSEC\n" + b"\x01\x02\x03SECRET-DXF-CONTENT" * 4
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


async def _select_persona(w, conn_maker) -> None:
    async with w.maker() as s:
        await s.execute(
            sql_text(
                "INSERT INTO conversation_personas (id, conversation_id, persona_id, position) "
                "VALUES (gen_random_uuid(), :c, :p, 0)"
            ),
            {"c": w.conversation_id, "p": w.persona.id},
        )
        await s.commit()


async def _store(
    w, files: list[tuple[bytes, str, str]], text: str = "files"
) -> list[AttachmentRef]:
    """A user message with *files*; the refs a turn would carry for them."""
    async with w.maker() as s:
        conversation = await s.get(Conversation, w.conversation_id)
        message = await persistence.persist_user_message(s, conversation, text)
        await persistence.persist_message_attachments(s, message, files, w.user.id)
        ids = (
            (
                await s.execute(
                    select(MessageAttachment.id)
                    .where(MessageAttachment.message_id == message.id)
                    .order_by(MessageAttachment.created_at, MessageAttachment.id)
                )
            )
            .scalars()
            .all()
        )
    return [
        AttachmentRef(
            index=i,
            media_type=media_type,
            data=b"",
            filename=name,
            attachment_id=ids[i],
            data_available=False,
            byte_size=len(data),
            sandbox_only=True,
        )
        for i, (data, media_type, name) in enumerate(files)
    ]


async def _supervised_turn(
    w, model: FunctionModel, refs: list[AttachmentRef], collector: OutputCollector, *, db=None
):
    async def _resolve(model_id, _db):
        return model

    audit_event_id = uuid.uuid4()

    async def go(session):
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            use_runner(w.runner),
            session_owner(SessionOwner(conversation_id=w.conversation_id)),
            output_collector(collector),
        ):
            return await Supervisor().run(
                user_id=w.user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="convert my drawing",
                db=session,
                conversation_id=w.conversation_id,
                attachments=None,  # a sandbox-only file is never BinaryContent
                attachment_refs=refs,
            )

    if db is not None:
        result = await go(db)
    else:
        async with w.maker() as session:
            result = await go(session)
    await drain_pending_writes()
    return result, audit_event_id


def _all_text(messages: list[ModelMessage]) -> str:
    parts: list[str] = []
    for m in messages:
        for p in getattr(m, "parts", []):
            content = getattr(p, "content", None)
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                parts.extend(str(c) for c in content)
            args = getattr(p, "args", None)
            if args is not None:
                parts.append(str(args))
    return "\n".join(parts)


@pytest.mark.asyncio
async def test_the_model_sees_name_size_and_token_never_the_bytes_and_the_file_crosses_both_ways():
    w = await _world()
    try:
        await _select_persona(w, None)
        refs = await _store(w, [(DXF, "application/dxf", "part.dxf")])
        sandbox_files: dict[str, Any] = {}

        def exec_result(argv: list[str]) -> ExecResponse:
            # "the tool": reads /work/in/part.dxf, writes /work/out/part.png
            sandbox_id = next(iter(w.runner.sandboxes))
            sandbox_files.update(w.runner.files[sandbox_id])
            w.runner.put(sandbox_id, "/work/out/part.png", PNG)
            return ExecResponse(outcome="completed", exit_code=0, stdout="ok", stderr="")

        w.runner.exec_result = exec_result
        model, seen = _script(
            _call("exec", command="dxf2png /work/in/part.dxf /work/out/part.png"),
            ModelResponse(parts=[TextPart("Converted: part.png")]),
        )
        collector = OutputCollector()

        result, audit_event_id = await _supervised_turn(w, model, refs, collector)

        # 1. The model was told the file by name, size and token ...
        first_messages, info = seen[0]
        prompt = _all_text(first_messages)
        assert '<attachment:0>: "part.dxf" (application/dxf, ' in prompt
        assert "[sandbox-only]" in prompt
        assert "import_attachment" in prompt
        system = prompt_of(first_messages)
        assert FILES_RULE_CHAT in system
        assert "import_attachment" in {t.name for t in info.function_tools}
        # ... and never received a byte of it, on any request of the run.
        for messages, _ in seen:
            assert "SECRET-DXF-CONTENT" not in _all_text(messages)
            for m in messages:
                if isinstance(m, ModelRequest):
                    for p in m.parts:
                        if isinstance(p, UserPromptPart):
                            assert isinstance(p.content, str)  # no BinaryContent
        # 2. The sandbox had the file (copied in before the command ran) ...
        assert sandbox_files["/work/in/part.dxf"] == DXF
        # ... and the model was told the result file was delivered.
        returns = _tool_returns(seen[1][0])
        assert "Copied into /work/in: /work/in/part.dxf" in returns[0]["note"]
        assert "Delivered to the user with your answer: part.png" in returns[0]["note"]
        assert returns[0]["delivered"] == [
            {"name": "part.png", "size_bytes": len(PNG), "media_type": "image/png"}
        ]
        # 3. The collector holds the file, sniffed from its bytes.
        assert [(f.name, f.media_type, f.data) for f in collector.files] == [
            ("part.png", "image/png", PNG)
        ]
        assert result.response == "Converted: part.png"
        # 4. The audit log: the call's arguments, the file traces; never the bytes.
        async with w.maker() as s:
            rows = (
                await s.execute(
                    select(AgentTraceEvent.event_type, AgentTraceEvent.payload).where(
                        AgentTraceEvent.audit_event_id == audit_event_id
                    )
                )
            ).all()
        kinds = [t for t, _ in rows]
        assert TraceEventType.ENVIRONMENT_FILE_IN.value in kinds
        assert TraceEventType.ENVIRONMENT_FILE_OUT.value in kinds
        assert "SECRET-DXF-CONTENT" not in str(rows)
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_import_attachment_resolves_an_earlier_turns_token_and_the_audit_keeps_the_token():
    w = await _world()
    try:
        await _select_persona(w, None)
        earlier = (await _store(w, [(DXF, "application/dxf", "old.dxf")]))[0]
        ref = AttachmentRef(
            index=0,
            media_type=earlier.media_type,
            data=b"",
            filename="old.dxf",
            attachment_id=earlier.attachment_id,
            data_available=False,
            byte_size=earlier.byte_size,
            earlier_turn=True,
        )
        model, seen = _script(
            _call("import_attachment", attachment="<attachment:0>"),
            _call("import_attachment", attachment="<attachment:7>"),
            ModelResponse(parts=[TextPart("done")]),
        )
        collector = OutputCollector()
        _, audit_event_id = await _supervised_turn(w, model, [ref], collector)

        prompt = _all_text(seen[0][0])
        assert "Earlier attachments in this conversation" in prompt
        assert '<attachment:0>: "old.dxf" (application/dxf, ' in prompt
        sandbox = next(iter(w.runner.sandboxes))
        assert w.runner.files[sandbox]["/work/in/old.dxf"] == DXF
        first = _tool_returns(seen[-1][0])[0]
        assert first["status"] == "imported"
        # The second call named a token that does not exist: a clear tool error.
        assert "not an attachment of this conversation" in _all_text(seen[-1][0])
        async with w.maker() as s:
            rows = (
                await s.execute(
                    select(AgentTraceEvent.event_type, AgentTraceEvent.payload).where(
                        AgentTraceEvent.audit_event_id == audit_event_id
                    )
                )
            ).all()
        called = [p for t, p in rows if t == "tool_called"]
        assert called and all("<attachment:" in str(p["arguments"]) for p in called)
        assert "SECRET-DXF-CONTENT" not in str(rows)
        assert b"SECRET-DXF-CONTENT" not in str(rows).encode()
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_no_database_transaction_is_open_during_any_file_transfer():
    w = await _world()
    observer = create_async_engine(ASYNC_URL, poolclass=NullPool)
    seen_states: list[tuple[str, str | None, int]] = []
    try:
        await _select_persona(w, None)
        refs = await _store(
            w, [(DXF, "application/dxf", "part.dxf"), (DXF, "application/dxf", "part2.dxf")]
        )
        async with w.maker() as turn_db:
            pid = (await turn_db.execute(sql_text("SELECT pg_backend_pid()"))).scalar_one()

            async def observe(call: str) -> None:
                await drain_pending_writes()
                async with observer.connect() as conn:
                    state = (
                        await conn.execute(
                            sql_text("SELECT state FROM pg_stat_activity WHERE pid = :pid"),
                            {"pid": pid},
                        )
                    ).scalar_one_or_none()
                    idle_tx = (
                        await conn.execute(
                            sql_text(
                                "SELECT count(*) FROM pg_stat_activity"
                                " WHERE datname = current_database()"
                                " AND state LIKE 'idle in transaction%'"
                                " AND pid <> pg_backend_pid()"
                            )
                        )
                    ).scalar_one()
                seen_states.append((call, state, idle_tx))

            w.runner.observe = observe

            def exec_result(argv: list[str]) -> ExecResponse:
                w.runner.put(next(iter(w.runner.sandboxes)), "/work/out/o.txt", b"out")
                return ExecResponse(outcome="completed", exit_code=0, stdout="", stderr="")

            w.runner.exec_result = exec_result
            model, _ = _script(
                _call("exec", command="make"),
                ModelResponse(parts=[TextPart("done")]),
            )
            await _supervised_turn(w, model, refs, OutputCollector(), db=turn_db)
        calls = [c for c, _, _ in seen_states]
        # copy-in writes, the command, then the listing / read / move of /work/out.
        assert calls.count("write_file") == 2
        assert "list_files" in calls and "read_file" in calls
        assert calls.index("write_file") < calls.index("exec") < calls.index("list_files")
        for call, state, idle_tx in seen_states:
            assert state == "idle", f"the turn's connection was {state!r} during {call}"
            assert idle_tx == 0, f"{idle_tx} connection(s) idle in a transaction during {call}"
    finally:
        await observer.dispose()
        await w.engine.dispose()
