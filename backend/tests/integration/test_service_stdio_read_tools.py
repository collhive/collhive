"""Read tools as me: a stdio MCP service whose server will not
list its tools without a real credential gets them read once with the ADMIN's own
credential or OAuth token (exactly as Try it resolves it), stored as that version's tools,
audited - and nothing of the credential is kept or shown.

The database and the services are real; the sandbox runner is the in-memory fake.
"""

from __future__ import annotations

import json
import os
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend import orchestrator
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.services import ServiceRevision
from backend.sandbox_runner.client import SandboxRunnerError
from backend.sandbox_runner.schemas import CallResponse
from backend.schemas.tool_services import ServiceCreate
from backend.services import me as me_service
from backend.services import service_tool_reader as reader
from backend.services import tool_services as svc
from backend.services.errors import NotFoundError, ValidationError
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    document,
    failure_response,
    use_service_runner,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
SPEC = """package: "@scope/server-thing@1.2.3"
command: ["server-thing"]
env:
  TOKEN: "{{ credential.value }}"
"""
CREDENTIAL = "adm-secret-credential-9981"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


class _Audit:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)

    def rows(self, action_type: AdminActionType) -> list[SimpleNamespace]:
        return [SimpleNamespace(**c) for c in self.calls if c["action_type"] == action_type]


@pytest.fixture(autouse=True)
def audit(monkeypatch) -> _Audit:
    recorder = _Audit()
    monkeypatch.setattr(svc, "write_admin_action", recorder)
    monkeypatch.setattr(reader, "write_admin_action", recorder)
    return recorder


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


def _tool(name: str, **overrides: Any) -> dict[str, Any]:
    tool = {
        "name": name,
        "description": f"Run {name}.",
        "input_schema": {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "properties": {"q": {"type": "string"}},
        },
        "read_only": False,
        "destructive": False,
    }
    tool.update(overrides)
    return tool


def _listing_response(tools: list[dict[str, Any]]) -> CallResponse:
    listing = {"runtime": "stdio_mcp", "context_api": 1, "tools": tools}
    return CallResponse(
        outcome="completed",
        exit_code=0,
        stdout=document(ok=True, result=listing, logs=[]) + "\n",
        stderr="",
        duration_seconds=0.2,
    )


async def _failed_service(db: AsyncSession, runner: ServiceRunner, **overrides: Any):
    """A stdio service (static credential) whose image is built and whose only version
    failed because the server would not start without a credential."""
    admin = make_actor(await make_user(db, is_admin=True))
    values: dict[str, Any] = {
        "display_name": f"MCP {uuid.uuid4().hex[:6]}",
        "runtime": "stdio_mcp",
        "source": SPEC,
        "auth_type": "static_api_key",
        "credential_scheme": "bearer",
        "network_allowlist": ["api.example.com:443"],
    }
    values.update(overrides)
    created = await svc.create_service(admin, ServiceCreate(**values))
    await orchestrator.run_once(lambda *_: runner)  # the image build
    revision = (
        await db.execute(select(ServiceRevision).where(ServiceRevision.service_id == created.id))
    ).scalar_one()
    revision.status = "failed"
    revision.error = "The server exited (exit code 1) before it answered: TOKEN is required"
    revision.finished_at = revision.created_at
    await db.flush()
    return admin, created, revision


@pytest.mark.asyncio
async def test_without_a_connected_credential_the_admin_is_asked_to_connect(db, runner):
    admin, created, revision = await _failed_service(db, runner)
    answer = await reader.read_tools_as_me(admin, created.id, revision.id)
    assert answer.outcome == "needs_credential"
    assert answer.needs_credential.server_id == created.id
    assert runner.created == [], "nothing ran"
    await db.refresh(revision)
    assert revision.status == "failed"


@pytest.mark.asyncio
async def test_with_the_admins_credential_the_tools_are_listed_stored_and_audited(
    db, runner, audit
):
    admin, created, revision = await _failed_service(db, runner)
    await me_service.set_static_credential(admin.id, created.id, CREDENTIAL)
    runner.call_handler = lambda request: _listing_response(
        [_tool("search", read_only=True), _tool("create_issue")]
    )

    answer = await reader.read_tools_as_me(admin, created.id, revision.id)

    assert answer.outcome == "ok" and answer.error is None
    assert answer.revision_id == revision.id
    assert [t.name for t in answer.tools] == ["search", "create_issue"]
    await db.refresh(revision)
    assert revision.status == "succeeded" and revision.error is None
    assert [t["name"] for t in revision.tools] == ["search", "create_issue"]
    assert revision.tools[0]["read_only"] is True
    fresh = await svc.get_service(created.id)
    assert fresh.draft_revision.id == revision.id
    assert [t.name for t in fresh.tools] == ["search", "create_issue"]

    # A service sandbox with the service's own network; the spec as JSON; list mode through
    # the call route with the admin's credential on stdin only.
    [request] = runner.created
    assert request.service is not None and request.service.max_concurrent_calls == 1
    assert request.egress is not None and request.egress.entries == ["api.example.com:443"]
    [(_sandbox, path, data)] = runner.writes
    assert path == "/work/launch.json" and json.loads(data)["program"] == "server-thing"
    assert CREDENTIAL not in data.decode()
    [(_s, call)] = runner.requests
    assert call.runtime == "stdio_mcp"
    assert call.payload["mode"] == "list"
    assert call.payload["context"]["credential"] == {"scheme": "bearer", "value": CREDENTIAL}
    assert call.payload["context"]["user"]["id"] == str(admin.id)
    assert runner.removed == runner.sandbox_ids or runner.removed, "the sandbox is deleted"

    [row] = audit.rows(AdminActionType.SERVICE_TOOLS_READ)
    payload = row.confirmed_payload
    assert payload["service_id"] == str(created.id) and payload["revision_id"] == str(revision.id)
    assert payload["tools"] == ["search", "create_issue"]
    assert CREDENTIAL not in json.dumps(payload) and CREDENTIAL not in answer.model_dump_json()


@pytest.mark.asyncio
async def test_the_listing_sandbox_carries_the_services_threads_per_call(db, runner):
    """The extraction sandbox runs under the service's own limit."""
    admin, created, revision = await _failed_service(db, runner, call_nproc=256)
    await me_service.set_static_credential(admin.id, created.id, CREDENTIAL)
    runner.call_handler = lambda request: _listing_response([_tool("read")])
    await reader.read_tools_as_me(admin, created.id, revision.id)
    [request] = runner.created
    assert request.service.call_nproc == 256


@pytest.mark.asyncio
async def test_the_servers_own_failure_is_shown_scrubbed_and_nothing_is_stored(db, runner):
    admin, created, revision = await _failed_service(db, runner)
    await me_service.set_static_credential(admin.id, created.id, CREDENTIAL)
    runner.call_handler = lambda request: failure_response(
        "crash",
        type="ServerExited",
        message=f"The server exited before it answered. Its error output: bad {CREDENTIAL} here",
        traceback="",
    )
    answer = await reader.read_tools_as_me(admin, created.id, revision.id)
    assert answer.outcome == "failed"
    assert "bad" in answer.error and CREDENTIAL not in answer.error
    await db.refresh(revision)
    assert revision.status == "failed" and revision.tools is None
    assert len(runner.removed) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tools", "needle"),
    [
        ([_tool("has space")], "name"),
        ([_tool("a", description="")], "description"),
        ([], "no tools"),
    ],
)
async def test_a_listing_with_a_bad_tool_is_refused_like_an_extraction(db, runner, tools, needle):
    admin, created, revision = await _failed_service(db, runner)
    await me_service.set_static_credential(admin.id, created.id, CREDENTIAL)
    runner.call_handler = lambda request: _listing_response(tools)
    answer = await reader.read_tools_as_me(admin, created.id, revision.id)
    assert answer.outcome == "failed" and needle in answer.error
    await db.refresh(revision)
    assert revision.status == "failed"


@pytest.mark.asyncio
async def test_a_runner_failure_is_an_answer_and_the_sandbox_is_still_deleted(db, runner):
    admin, created, revision = await _failed_service(db, runner)
    await me_service.set_static_credential(admin.id, created.id, CREDENTIAL)

    def boom(request):
        raise SandboxRunnerError("the runner fell over")

    runner.call_handler = boom
    answer = await reader.read_tools_as_me(admin, created.id, revision.id)
    assert answer.outcome == "failed" and "runner" in answer.error
    assert len(runner.removed) == 1


@pytest.mark.asyncio
async def test_the_default_target_is_the_newest_version_of_the_current_definition(db, runner):
    admin, created, revision = await _failed_service(db, runner)
    await me_service.set_static_credential(admin.id, created.id, CREDENTIAL)
    runner.call_handler = lambda request: _listing_response([_tool("search")])
    answer = await reader.read_tools_as_me(admin, created.id, None)
    assert answer.outcome == "ok" and answer.revision_id == revision.id


@pytest.mark.asyncio
async def test_refusals(db, runner):
    admin, created, revision = await _failed_service(db, runner)
    with pytest.raises(NotFoundError):
        await reader.read_tools_as_me(admin, uuid.uuid4(), None)
    with pytest.raises(NotFoundError):
        await reader.read_tools_as_me(admin, created.id, uuid.uuid4())
    # A version still being extracted is not readable yet.
    revision.status = "queued"
    revision.finished_at = None
    await db.flush()
    answer = await reader.read_tools_as_me(admin, created.id, revision.id)
    assert answer.outcome == "not_runnable"
    code = await svc.create_service(
        admin, ServiceCreate(display_name="Code", runtime="python", source="x = 1\n")
    )
    with pytest.raises(ValidationError) as exc:
        await reader.read_tools_as_me(admin, code.id, None)
    assert exc.value.detail["code"] == "tools_not_readable"


# --- the published version's tools never change without a publish ---------------------------------


async def _published_service(db, runner):
    admin, created, revision = await _failed_service(db, runner)
    await me_service.set_static_credential(admin.id, created.id, CREDENTIAL)
    runner.call_handler = lambda request: _listing_response([_tool("search", read_only=True)])
    assert (await reader.read_tools_as_me(admin, created.id, revision.id)).outcome == "ok"
    await svc.publish_revision(admin, created.id, revision.id)
    return admin, created, revision


@pytest.mark.asyncio
async def test_a_published_version_is_never_read_again(db, runner):
    from backend.services.errors import ConflictError

    admin, created, revision = await _published_service(db, runner)
    runner.call_handler = lambda request: _listing_response(
        [_tool("search", read_only=True), _tool("delete_everything")]
    )
    runner.created.clear()
    for target in (revision.id, None):  # the newest version IS the published one
        with pytest.raises(ConflictError) as exc:
            await reader.read_tools_as_me(admin, created.id, target)
        assert exc.value.detail["code"] == "read_tools_published"
    assert runner.created == [], "nothing ran"
    await db.refresh(revision)
    assert [t["name"] for t in revision.tools] == ["search"]
    assert (await svc.get_service(created.id)).manifest_tool_names == ["search"]


@pytest.mark.asyncio
async def test_a_publish_that_races_a_read_wins_and_the_store_is_refused(db, runner):
    """The version is unpublished when the read starts and published while the server is being
    listed: the store re-checks under the service row lock and refuses."""
    from backend.services.errors import ConflictError

    admin, created, revision = await _failed_service(db, runner)
    await me_service.set_static_credential(admin.id, created.id, CREDENTIAL)
    runner.call_handler = lambda request: _listing_response([_tool("search", read_only=True)])
    # A version that succeeded (the draft), not yet published.
    assert (await reader.read_tools_as_me(admin, created.id, revision.id)).outcome == "ok"
    runner.call_handler = lambda request: _listing_response(
        [_tool("search", read_only=True), _tool("delete_everything")]
    )
    original = reader._list

    async def listing_then_publish(*args, **kwargs):
        result = await original(*args, **kwargs)
        await svc.publish_revision(admin, created.id, revision.id)
        return result

    with patch.object(reader, "_list", listing_then_publish), pytest.raises(ConflictError) as exc:
        await reader.read_tools_as_me(admin, created.id, revision.id)
    assert exc.value.detail["code"] == "read_tools_published"
    await db.refresh(revision)
    assert [t["name"] for t in revision.tools] == ["search"]
