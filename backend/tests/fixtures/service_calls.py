"""A fake sandbox runner and a world for service-call tests.

``ServiceRunner`` is the session fixture's in-memory runner
(``backend.tests.fixtures.environment_sessions.SessionRunner``) plus the call
route: ``POST /sandboxes/{id}/calls`` answers what ``call_handler`` returns for
the request (default: an ``ok`` document echoing the tool and its arguments),
can be told to answer ``busy`` a number of times, can hold a call on a gate, and
records every request. The database, the services, the dispatch and the
orchestrator stay real.

``use_service_runner`` patches the places the runtime asks for a client.
``make_service_world`` is a service with a ready image and a succeeded revision,
a user, and a persona the user is connected to that attaches the service.
``drive`` makes one call through the chat dispatch chokepoint
(``PersonaSubagent._execute_skill_call``).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend import orchestrator
from backend.agents.groups.base import PersonaSubagent
from backend.db.models.services import Service, ServiceRevision
from backend.sandbox_runner.client import SandboxBusyClientError
from backend.sandbox_runner.schemas import CallRequest, CallResponse, DaemonInfo, SessionInfo
from backend.schemas.service_stream import stream_json
from backend.schemas.tool_services import ServiceCreate, ServiceResponse
from backend.services import service_revisions
from backend.services import tool_services as svc
from backend.tests.fixtures.environment_sessions import SessionRunner
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.fixtures.runners import use_fake_runner
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_execution_environments import _llm_model
from backend.tests.integration.test_user_personas_service import make_user

SOURCE = (
    "from collhive import tool\n\n@tool(read_only=True)\n"
    "def search(context, q: str, limit: int = 5):\n"
    "    '''Search.'''\n"
)
NODE_SOURCE = (
    'import { tool } from "collhive";\n'
    'export const search = tool({description: "Search.", readOnly: true, '
    'parameters: {q: {type: "string"}}}, async (context, args) => args);\n'
)

SEARCH_TOOL: dict[str, Any] = {
    "name": "search",
    "description": "Search.",
    "input_schema": {
        "type": "object",
        "properties": {
            "q": {"type": "string", "x-collhive-allow-leading-dash": True},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "mode": {"type": "string", "enum": ["fast", "best"]},
        },
        "required": ["q"],
        "additionalProperties": False,
    },
    "read_only": True,
    "destructive": False,
}


def file_tool_spec(name: str = "upload", *, read_only: bool = False) -> dict[str, Any]:
    """A tool taking one file (an ``<attachment:N>`` token, marked) and a folder."""
    return {
        "name": name,
        "description": "Upload a file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "A file.",
                    "x-collhive-attachment": True,
                },
                "folder": {"type": "string"},
            },
            "required": ["file"],
            "additionalProperties": False,
        },
        "read_only": read_only,
        "destructive": False,
    }


def document(**fields: Any) -> str:
    """One shim result document, as stdout carries it (last line)."""
    return json.dumps(fields)


def ok_response(
    result: Any = None,
    *,
    logs: list[str] | None = None,
    files: list[dict[str, Any]] | None = None,
) -> CallResponse:
    """An ``ok`` document; *files* is its ``files`` part (a service's sent files)."""
    doc: dict[str, Any] = {"ok": True, "result": result, "logs": logs or []}
    if files is not None:
        doc["files"] = files
    return CallResponse(
        outcome="completed",
        exit_code=0,
        stdout=document(**doc) + "\n",
        stderr="",
        duration_seconds=0.01,
    )


def failure_response(
    kind: str, *, exit_code: int = 1, logs: list[str] | None = None, **fields: Any
):
    return CallResponse(
        outcome="completed",
        exit_code=exit_code,
        stdout=document(ok=False, kind=kind, logs=logs or [], **fields) + "\n",
        stderr="",
        duration_seconds=0.01,
    )


class ServiceRunner(SessionRunner):
    """The runner, in memory, with the call route."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[tuple[str, CallRequest]] = []
        self.call_handler: (
            Callable[[CallRequest], CallResponse | Awaitable[CallResponse]] | None
        ) = None
        # The next N calls answer `busy` (409).
        self.busy_for = 0
        # What a busy answer raises (default: the generic `busy`).
        self.busy_error: Exception | None = None
        self.call_gate: asyncio.Event | None = None
        # The kept-open processes, by sandbox and key (their request count,
        # labels and times), and the ends asked for, as (sandbox_id, key).
        self.live_sessions: dict[str, dict[str, dict[str, Any]]] = {}
        self.ended_sessions: list[tuple[str, str]] = []
        # What the runner says of each sandbox's daemons, and an error it raises instead.
        self.daemon_infos: dict[str, list[DaemonInfo]] = {}
        self.daemons_error: Exception | None = None

    async def call(self, sandbox_id: str, request: CallRequest) -> CallResponse:
        await self._seen("call")
        self._alive(sandbox_id)
        self.requests.append((sandbox_id, request))
        if self.busy_for > 0:
            self.busy_for -= 1
            if self.busy_error is not None:
                raise self.busy_error
            raise SandboxBusyClientError("the sandbox runs its maximum number of calls")
        if self.call_gate is not None:
            await self.call_gate.wait()
        self._maybe_lost(sandbox_id)
        if self.call_handler is not None:
            answer = self.call_handler(request)
            if asyncio.iscoroutine(answer):
                answer = await answer
        else:
            answer = ok_response({"tool": request.payload["tool"], "args": request.payload["args"]})
        if request.session is not None:
            live = self.live_sessions.setdefault(sandbox_id, {})
            reused = request.session.key in live
            state = live.setdefault(
                request.session.key,
                {"meta": dict(request.session.meta), "started": datetime.now(UTC), "requests": 0},
            )
            state["requests"] += 1
            state["last_used"] = datetime.now(UTC)
            answer = answer.model_copy(update={"session_reused": reused, "session_ended": False})
        return answer

    async def list_daemons(self, sandbox_id: str) -> list[DaemonInfo]:
        await self._seen("list_daemons")
        if self.daemons_error is not None:
            raise self.daemons_error
        self._alive(sandbox_id)
        return list(self.daemon_infos.get(sandbox_id, []))

    async def list_sessions(self, sandbox_id: str) -> list[SessionInfo]:
        await self._seen("list_sessions")
        self._alive(sandbox_id)
        return [
            SessionInfo(
                key=key,
                meta=state["meta"],
                started_at=state["started"].timestamp(),
                last_used_at=state["last_used"].timestamp(),
                busy=False,
                requests=state["requests"],
            )
            for key, state in self.live_sessions.get(sandbox_id, {}).items()
        ]

    async def end_session(self, sandbox_id: str, key: str) -> bool:
        await self._seen("end_session")
        self._alive(sandbox_id)
        self.ended_sessions.append((sandbox_id, key))
        return self.live_sessions.get(sandbox_id, {}).pop(key, None) is not None

    @property
    def sandbox_ids(self) -> list[str]:
        return list(self.sandboxes)

    def payloads(self) -> list[dict[str, Any]]:
        return [request.payload for _sandbox, request in self.requests]


@contextmanager
def use_service_runner(runner: ServiceRunner) -> Iterator[None]:
    """Every runner a caller asks for is *runner* (``backend.tests.fixtures.runners``)."""
    with use_fake_runner(runner):
        yield


@dataclass
class ServiceWorld:
    admin: Any
    service: ServiceResponse
    user: Any
    persona: Any
    runner: ServiceRunner
    revision: ServiceRevision
    extra: dict[str, Any] = field(default_factory=dict)


async def finish_revision(
    db: AsyncSession,
    service_id: uuid.UUID,
    *,
    source: str,
    image_hash: str,
    tools: list[dict[str, Any]],
    runtime: str = "python",
    minutes: int = 0,
    publish: bool = False,
    hooks: list[str] | None = None,
    daemons: list[dict[str, Any]] | None = None,
    files: list[Any] | None = None,
    stream: Any = None,
    settings: list[dict[str, Any]] | None = None,
) -> ServiceRevision:
    """A succeeded revision inserted directly (nothing here runs extraction).
    *publish*: also make it the one employees call (the service's published
    revision), as an admin's Publish would."""
    created = datetime.now(UTC) - timedelta(days=1) + timedelta(minutes=minutes)
    daemons = [
        d.model_dump(mode="json", exclude_none=True) if hasattr(d, "model_dump") else d
        for d in daemons or []
    ]
    stream = stream_json(stream)
    row = ServiceRevision(
        service_id=service_id,
        source=source,
        daemons=daemons or None,
        stream=stream,
        settings=settings or None,
        files=[f.model_dump() if hasattr(f, "model_dump") else f for f in files or []],
        source_hash=service_revisions.source_hash(
            source, daemons, stream, settings=settings or None
        ),
        image_hash=image_hash,
        runtime=runtime,
        status="succeeded",
        tools=tools,
        hooks=list(hooks or []),
        created_at=created,
        started_at=created,
        finished_at=created + timedelta(seconds=20),
    )
    db.add(row)
    await db.flush()
    if publish:
        service = await db.get(Service, service_id)
        service.published_revision_id = row.id
        service.published_at = created + timedelta(seconds=30)
        await db.flush()
    return row


def tool_spec(name: str, *, read_only: bool = True) -> dict[str, Any]:
    """A tool of a revision, like ``SEARCH_TOOL`` under another name, read-only
    or (``read_only=False``) mutating."""
    return {**SEARCH_TOOL, "name": name, "read_only": read_only, "destructive": not read_only}


async def make_service_world(
    db: AsyncSession,
    runner: ServiceRunner | None = None,
    *,
    tools: list[dict[str, Any]] | None = None,
    hooks: list[str] | None = None,
    **overrides: Any,
) -> ServiceWorld:
    """A service whose image the (fake) runner has built, with a succeeded
    revision, a connected user and a persona attaching it."""
    runner = runner or ServiceRunner()
    admin = make_actor(await make_user(db, is_admin=True))
    values: dict[str, Any] = {
        "display_name": f"Files {uuid.uuid4().hex[:6]}",
        "runtime": "python",
        "source": SOURCE,
    }
    values.update(overrides)
    created = await svc.create_service(admin, ServiceCreate(**values))
    await orchestrator.run_once(lambda *_: runner)  # the queued image build
    revision = await finish_revision(
        db,
        created.id,
        source=values["source"],
        image_hash=created.image_hash,
        tools=tools or [SEARCH_TOOL],
        runtime=values["runtime"],
        minutes=1,
        publish=True,
        hooks=hooks,
        daemons=created.daemons,
        files=created.files,
        stream=created.stream,
        settings=[s.model_dump(mode="json", exclude_none=True) for s in created.settings or []],
    )
    user = await make_user(db)
    persona = await make_persona(db, model_id=(await _llm_model(db)).id)
    await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, created.id, None)
    return ServiceWorld(admin, created, user, persona, runner, revision)


async def drive(
    world: ServiceWorld,
    db: AsyncSession,
    arguments: dict[str, Any],
    *,
    tool: str = "search",
    audit_event_id: uuid.UUID | None = None,
    seq_ref: list[int] | None = None,
    failed_calls: list[dict[str, Any]] | None = None,
    tool_error_policy: str = "retry_read_only",
    user: Any = None,
    budget: Any = None,
    attachment_refs: list[Any] | None = None,
) -> Any:
    """One call through the chat dispatch chokepoint, as the world's user."""
    subagent = PersonaSubagent(world.persona.id, None)
    return await subagent._execute_skill_call(
        None,
        arguments,
        mcp_server_id=world.service.id,
        mcp_tool=tool,
        user_id=(user or world.user).id,
        audit_event_id=audit_event_id or uuid.uuid4(),
        db=db,
        persona=world.persona,
        server_name=world.service.display_name,
        seq_ref=seq_ref if seq_ref is not None else [0],
        position_ref=[0],
        calls=[],
        failed_calls=failed_calls if failed_calls is not None else [],
        tool_error_policy=tool_error_policy,
        budget=budget,
        attachment_refs=attachment_refs,
    )


def setting_body(**fields: Any):
    """A whole per-tool setting body (every field is required on the wire): the defaults are
    on, the server's own classification and description."""
    from backend.schemas.tool_services import ServiceToolSettingBody

    values = {
        "enabled": True,
        "read_only": None,
        "destructive": None,
        "description": None,
        "live_view": None,
    }
    values.update(fields)
    return ServiceToolSettingBody(**values)
