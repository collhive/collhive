"""Try it and the Admin Assistant with files: an admin sends a
file to a service tool for ONE run (never stored) and gets back the files it
sent, from the response itself; the Assistant's ``try_service_tool`` takes the admin's attached
files by token (tested in ``test_assistant_parity_service_tools.py``) and reports sent files by
name and size only."""

from __future__ import annotations

import base64
import json
import os
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.constants import SERVICE_CALL_FILES_MAX_BYTES
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.schemas.tool_services import ServiceTryFile, ServiceTryRequest
from backend.services import service_try
from backend.services.errors import ValidationError
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    file_tool_spec,
    make_service_world,
    ok_response,
    use_service_runner,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
TOKEN = "<attachment:0>"
CONTENT = b"id,total\n1,41\n"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


@pytest_asyncio.fixture
async def db():
    from backend.tests.integration.conftest import _current_test_session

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


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


class _Audit:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> None:
        self.calls.append(kwargs)

    def of(self, action_type):
        return [c["confirmed_payload"] for c in self.calls if c["action_type"] == action_type]


@pytest.fixture(autouse=True)
def audit():
    recorder = _Audit()
    with (
        patch("backend.services.tool_services.write_admin_action", recorder),
        patch("backend.services.service_try.write_admin_action", recorder),
        patch("backend.admin_agent.tools.wrapper.write_trace_event"),
    ):
        yield recorder


def _file(token=TOKEN, name="totals.csv", data=CONTENT, content_type="text/csv"):
    return ServiceTryFile(token=token, name=name, content_type=content_type, data_base64=_b64(data))


async def _world(db, runner, *, read_only=False):
    return await make_service_world(
        db, runner, tools=[file_tool_spec("upload", read_only=read_only)]
    )


def _read_back(request):
    payload = request.payload
    entry = payload["files"][payload["args"]["file"]]
    return ok_response(
        {"read": len(base64.b64decode(entry["data"])), "name": entry["name"]},
        files=[{"name": "receipt.txt", "data": _b64(b"stored 14 bytes")}],
    )


@pytest.mark.asyncio
async def test_try_it_sends_the_file_for_this_run_and_returns_the_files_the_call_sent(
    db, runner, audit
):
    world = await _world(db, runner)
    runner.call_handler = _read_back
    answer = await service_try.try_service(
        world.admin,
        world.service.id,
        ServiceTryRequest(tool="upload", arguments={"file": TOKEN}, files=[_file()]),
    )
    assert answer.ok and answer.result == {"read": len(CONTENT), "name": "totals.csv"}
    (payload,) = runner.payloads()
    assert payload["args"] == {"file": TOKEN}
    assert base64.b64decode(payload["files"][TOKEN]["data"]) == CONTENT
    # The sent file comes back in the response itself, by name, size and bytes.
    (sent,) = answer.files
    assert (sent.name, sent.size, sent.content_type) == ("receipt.txt", 15, "text/plain")
    assert base64.b64decode(sent.data_base64) == b"stored 14 bytes"
    # The result is the tool's own: nothing was delivered to a collector.
    assert "delivered_files" not in json.dumps(answer.result)
    # Audited by name and size only.
    (tried,) = audit.of(AdminActionType.SERVICE_TRIED)
    assert tried["files_read"] == [{"token": TOKEN, "name": "totals.csv", "size": len(CONTENT)}]
    assert tried["files_sent"] == [
        {"name": "receipt.txt", "size": 15, "content_type": "text/plain"}
    ]
    assert "stored 14 bytes" not in json.dumps(audit.calls, default=str)
    assert _b64(CONTENT) not in json.dumps(audit.calls, default=str)


@pytest.mark.asyncio
async def test_try_it_without_files_has_none_in_its_answer(db, runner):
    world = await make_service_world(db, runner)
    answer = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="search", arguments={"q": "x"})
    )
    assert answer.ok and answer.files == []
    assert "files" not in runner.payloads()[0]


@pytest.mark.asyncio
async def test_a_token_argument_with_no_file_attached_is_refused_before_it_runs(db, runner):
    world = await _world(db, runner)
    answer = await service_try.try_service(
        world.admin, world.service.id, ServiceTryRequest(tool="upload", arguments={"file": TOKEN})
    )
    assert answer.outcome == "refused" and not answer.ok
    assert "'file'" in answer.error and "no file" in answer.error.lower()
    assert runner.payloads() == []


@pytest.mark.asyncio
async def test_a_malformed_or_oversize_file_set_is_a_validation_error(db, runner):
    world = await _world(db, runner)
    with pytest.raises(ValidationError):
        await service_try.try_service(
            world.admin,
            world.service.id,
            ServiceTryRequest(
                tool="upload", arguments={"file": "plain"}, files=[_file(token="not-a-token")]
            ),
        )
    with pytest.raises(ValidationError):
        await service_try.try_service(
            world.admin,
            world.service.id,
            ServiceTryRequest(
                tool="upload",
                arguments={"file": TOKEN},
                files=[
                    ServiceTryFile(token=TOKEN, name="x", content_type=None, data_base64="!!notb64")
                ],
            ),
        )
    big = b"x" * (SERVICE_CALL_FILES_MAX_BYTES + 1)
    with pytest.raises(ValidationError, match="16 MB"):
        await service_try.try_service(
            world.admin,
            world.service.id,
            ServiceTryRequest(tool="upload", arguments={"file": TOKEN}, files=[_file(data=big)]),
        )
    assert runner.payloads() == []


@pytest.mark.asyncio
async def test_a_sent_file_over_a_limit_fails_the_try_run_naming_it(db, runner):
    world = await _world(db, runner)
    huge = base64.b64encode(b"x" * (SERVICE_CALL_FILES_MAX_BYTES + 1)).decode()
    runner.call_handler = lambda request: ok_response(
        "done", files=[{"name": "huge.bin", "data": huge}]
    )
    answer = await service_try.try_service(
        world.admin,
        world.service.id,
        ServiceTryRequest(tool="upload", arguments={"file": "plain"}),
    )
    assert answer.outcome == "files_refused" and not answer.ok and answer.files == []
    assert "huge.bin" in answer.error


# --- the Admin Assistant --------------------------------------------------------------------


class _Asked:
    def __init__(self) -> None:
        self.tools: list[str] = []

    async def __call__(self, tool, args) -> bool:
        self.tools.append(tool.name)
        return True


async def _tool(args: dict, actor, **kwargs) -> SimpleNamespace:
    ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
    result = await run_admin_tool(
        get_admin_tool("try_service_tool"), args, actor=actor, audit_ctx=ctx, **kwargs
    )
    return SimpleNamespace(status=result.status, payload=result.payload, error=result.error)


@pytest.mark.asyncio
async def test_the_assistant_refuses_a_file_token_that_names_no_attached_file_before_any_card(
    db, runner
):
    world = await _world(db, runner, read_only=True)
    asked = _Asked()
    refused = await _tool(
        {"service_id": str(world.service.id), "tool": "upload", "arguments": {"file": TOKEN}},
        world.admin,
        confirm_cb=asked,
    )
    assert refused.status == "error"
    assert TOKEN in refused.error and "names no file" in refused.error
    assert asked.tools == [] and runner.payloads() == []


@pytest.mark.asyncio
async def test_the_assistant_is_told_the_files_a_call_sent_by_name_and_size_only(db, runner):
    world = await _world(db, runner, read_only=True)
    runner.call_handler = lambda request: ok_response(
        "done", files=[{"name": "report.txt", "data": _b64(b"SECRET-REPORT-BYTES")}]
    )
    result = await _tool(
        {"service_id": str(world.service.id), "tool": "upload", "arguments": {"file": "plain"}},
        world.admin,
        confirm_cb=_Asked(),
    )
    assert result.status == "success", result.error
    (sent,) = result.payload["files"]
    assert (sent["name"], sent["size"], sent["content_type"]) == ("report.txt", 19, "text/plain")
    assert "SECRET-REPORT-BYTES" not in json.dumps(result.payload)
    assert _b64(b"SECRET-REPORT-BYTES") not in json.dumps(result.payload)


@pytest.mark.asyncio
async def test_oversize_files_are_refused_before_anything_is_decoded(db, runner):
    world = await _world(db, runner)
    # 16 MiB + a little of base64 text: its size is known from its length alone.
    text = "A" * ((SERVICE_CALL_FILES_MAX_BYTES // 3 + 10) * 4)
    request = ServiceTryRequest(
        tool="upload",
        arguments={"file": TOKEN},
        files=[ServiceTryFile(token=TOKEN, name="huge.bin", data_base64=text)],
    )
    with patch("backend.services.service_try.base64.b64decode", side_effect=AssertionError):
        with pytest.raises(ValidationError, match="16 MB"):
            await service_try.try_service(world.admin, world.service.id, request)
    assert runner.payloads() == []


@pytest.mark.asyncio
async def test_the_try_route_refuses_a_body_far_over_the_files_limit_with_413(db, runner):
    from httpx import ASGITransport, AsyncClient

    from backend.api.admin.deps import get_admin_user
    from backend.main import create_app

    world = await _world(db, runner)
    app = create_app()

    async def override():
        return world.admin

    app.dependency_overrides[get_admin_user] = override
    body = json.dumps(
        {
            "tool": "upload",
            "arguments": {"file": TOKEN},
            "files": [
                {
                    "token": TOKEN,
                    "name": "huge.bin",
                    "data_base64": "A" * ((SERVICE_CALL_FILES_MAX_BYTES // 3 * 2) * 4),
                }
            ],
        }
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/api/admin/tools/services/{world.service.id}/try",
            content=body,
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413, response.text
    assert "16 MB" in json.dumps(response.json())
    assert runner.payloads() == []
