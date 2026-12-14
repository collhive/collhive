"""The sandbox runner's API: bearer-token auth on every route.
Driven through the real app over an in-memory ASGI
transport — no port, no network.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from backend.constants import (
    SANDBOX_RUNNER_MAX_CALL_BYTES,
    SANDBOX_RUNNER_MAX_JSON_BYTES,
    SANDBOX_RUNNER_MAX_UPLOAD_BYTES,
)
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.sandboxes import SandboxService
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

TOKEN = "unit-test-runner-token"


def _service(tmp_path, *, reachable: bool = True) -> SandboxService:
    handle = EmulatedHandle(EmulatedDocker(tmp_path), reachable=reachable)
    return SandboxService(handle, runtime="runc", max_output_bytes=1024)


@pytest.fixture
def app(tmp_path):
    return create_runner_app(token=TOKEN, service=_service(tmp_path))


async def _get(app, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sandbox-runner"
    ) as client:
        return await client.get(path, headers=headers or {})


@pytest.mark.asyncio
async def test_healthz_with_the_right_token(app):
    response = await _get(app, "/healthz", {"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "docker": "reachable",
        "runner_id": "default",
        "host_cpus": None,
        "host_memory_mib": None,
        "gpus": [],
    }


@pytest.mark.asyncio
async def test_healthz_reports_degraded_without_docker(tmp_path):
    app = create_runner_app(token=TOKEN, service=_service(tmp_path, reachable=False))
    response = await _get(app, "/healthz", {"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "docker": "unreachable",
        "runner_id": "default",
        "host_cpus": None,
        "host_memory_mib": None,
        "gpus": [],
    }


@pytest.mark.asyncio
async def test_the_lifespan_sweeps_at_startup_and_closes_docker(tmp_path):
    service = _service(tmp_path)
    swept = []

    async def sweep():
        swept.append(True)
        return []

    service.sweep = sweep
    app = create_runner_app(token=TOKEN, service=service, sweep_interval=3600)
    async with app.router.lifespan_context(app):
        for _ in range(50):
            if swept:
                break
            await asyncio.sleep(0.01)
    assert swept == [True], "one sweep at startup, the next only after the interval"
    assert service._handle.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(("swap_limit", "warns"), [(False, True), (True, False), (None, False)])
async def test_the_lifespan_warns_once_when_the_daemon_cannot_limit_swap(
    tmp_path, caplog, swap_limit, warns
):
    """Warn, never refuse; an unknown answer stays quiet."""
    handle = EmulatedHandle(EmulatedDocker(tmp_path), swap_limit=swap_limit)
    service = SandboxService(handle, runtime="runc", max_output_bytes=1024)
    app = create_runner_app(token=TOKEN, service=service, sweep_interval=3600)
    with caplog.at_level("WARNING", logger="backend.sandbox_runner.sandboxes"):
        async with app.router.lifespan_context(app):
            pass
    messages = [r.getMessage() for r in caplog.records if "no swap limit support" in r.getMessage()]
    assert len(messages) == (1 if warns else 0)


@pytest.mark.asyncio
async def test_the_bearer_scheme_is_case_insensitive(app):
    response = await _get(app, "/healthz", {"Authorization": f"bearer {TOKEN}"})
    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Bearer {TOKEN}x"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": TOKEN},
        {"X-Sandbox-Runner-Token": TOKEN},
    ],
    ids=[
        "missing",
        "empty",
        "scheme-only",
        "scheme-blank",
        "wrong",
        "prefix-match",
        "basic-scheme",
        "no-scheme",
        "other-header",
    ],
)
async def test_healthz_refuses_without_the_right_token(app, headers):
    response = await _get(app, "/healthz", headers)
    assert response.status_code == 401
    assert response.json() == {"detail": "unauthorized"}
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_unknown_routes_and_docs_do_not_exist(app):
    """No OpenAPI/docs surface on the internal API."""
    for path in ("/docs", "/redoc", "/openapi.json"):
        response = await _get(app, path, {"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 404, path


def test_every_route_carries_the_token_dependency(app):
    """The token check is app-wide, so a route added later cannot forget it."""
    assert len(app.router.dependencies) == 1


def test_an_empty_token_cannot_build_the_app(tmp_path):
    with pytest.raises(ValueError):
        create_runner_app(token="", service=_service(tmp_path))


# --- the guard middleware: before any body is read ----------------------


async def _asgi(app, method: str, path: str, headers: list, chunks: list[bytes]):
    """Drive the app at the raw ASGI seam, counting what it receives."""
    received = []
    messages = [
        {"type": "http.request", "body": chunk, "more_body": i < len(chunks) - 1}
        for i, chunk in enumerate(chunks or [b""])
    ]
    sent = []

    async def receive():
        message = messages.pop(0) if messages else {"type": "http.disconnect"}
        received.append(message)
        return message

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"path=f",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("sandbox-runner", 8100),
    }
    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, received


_SANDBOX = "a" * 64


@pytest.mark.asyncio
async def test_an_unauthenticated_request_is_refused_before_its_body_is_read(app):
    huge = [b"x" * 1024 * 1024] * 8
    status, received = await _asgi(app, "POST", "/sandboxes", [], huge)
    assert status == 401
    assert received == [], "the body must never be received"


@pytest.mark.asyncio
async def test_a_declared_oversize_body_is_refused_before_reading(app):
    headers = [
        (b"authorization", f"Bearer {TOKEN}".encode()),
        (b"content-length", str(SANDBOX_RUNNER_MAX_JSON_BYTES + 1).encode()),
    ]
    status, received = await _asgi(app, "POST", "/sandboxes", headers, [b"{}"])
    assert status == 413 and received == []


@pytest.mark.asyncio
async def test_a_chunked_upload_is_capped_while_it_streams(app):
    headers = [(b"authorization", f"Bearer {TOKEN}".encode())]  # no Content-Length
    chunk = b"x" * (1024 * 1024)
    chunks = [chunk] * (SANDBOX_RUNNER_MAX_UPLOAD_BYTES // len(chunk) + 4)
    status, received = await _asgi(app, "PUT", f"/sandboxes/{_SANDBOX}/files", headers, chunks)
    assert status == 413
    assert len(received) < len(chunks), "reading stopped at the cap"


@pytest.mark.asyncio
async def test_a_json_body_is_capped_lower_than_an_upload(app):
    headers = [(b"authorization", f"Bearer {TOKEN}".encode())]
    chunk = b"x" * (1024 * 1024)
    chunks = [chunk] * (SANDBOX_RUNNER_MAX_JSON_BYTES // len(chunk) + 2)
    status, _ = await _asgi(app, "POST", f"/sandboxes/{_SANDBOX}/exec", headers, chunks)
    assert status == 413


@pytest.mark.asyncio
async def test_a_service_call_may_carry_files_above_the_json_cap_but_not_above_its_own(app):
    """A call's stdin document holds the files it may read, so the
    `/calls` body gets the files' allowance on top of the JSON cap; every other
    JSON route keeps the lower one."""
    headers = [(b"authorization", f"Bearer {TOKEN}".encode())]
    assert SANDBOX_RUNNER_MAX_CALL_BYTES > SANDBOX_RUNNER_MAX_JSON_BYTES
    path = f"/sandboxes/{_SANDBOX}/calls"
    # A declared size between the two caps is read, not refused.
    between = headers + [(b"content-length", str(SANDBOX_RUNNER_MAX_JSON_BYTES + 1).encode())]
    status, received = await _asgi(app, "POST", path, between, [b"{}"])
    assert status != 413 and received
    over = headers + [(b"content-length", str(SANDBOX_RUNNER_MAX_CALL_BYTES + 1).encode())]
    status, received = await _asgi(app, "POST", path, over, [b"{}"])
    assert status == 413 and received == []
    chunk = b"x" * (1024 * 1024)
    chunks = [chunk] * (SANDBOX_RUNNER_MAX_CALL_BYTES // len(chunk) + 2)
    status, _ = await _asgi(app, "POST", path, headers, chunks)
    assert status == 413


@pytest.mark.asyncio
async def test_a_websocket_is_refused_outright(app):
    sent = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "websocket",
        "path": "/healthz",
        "headers": [(b"authorization", f"Bearer {TOKEN}".encode())],
    }
    await app(scope, receive, send)
    assert sent == [{"type": "websocket.close", "code": 1008}]
