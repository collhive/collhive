"""Integration tests for API wrapper HTTP dispatch runtime.

Targets:
  - backend/api_wrappers/http_transport.py: `_norm_key` (pure fn) + `dispatch_http`
    (path/query/body/header param placement, arg-name normalisation, token
    injection, 4xx/5xx handling with no retry, JSON response parsing).
  - backend/api_wrappers/runtime.py: `dispatch_operation` (branches on
    wrapper.transport, wraps every transport error into a DispatchResult —
    the docstring promises it *never raises*, verified below including the
    unknown-transport case) and `dispatch_wrapper_tool` (wrapper/operation
    resolution, the OAuth token flow, error wrapping into WrapperDispatchError).

Audit hookup: neither `dispatch_operation` nor `dispatch_wrapper_tool` writes
an audit row itself. The caller — `backend/agents/groups/base.py` (~line 930,
inside the chat tool-call loop) — is responsible for the `audit_tool_calls`
row for a real chat turn. That's out of scope here and already exercised by
existing groups/base.py-level tests; this file does not assert an audit row
for the runtime-dispatch path. (The *admin test-operation endpoint*'s own
`audit_admin_actions` row is a separate thing, covered in
test_wrapper_test_operation_endpoint.py — item 6.)

`dispatch_http` is driven against a MOCKED HTTP endpoint via
`httpx.MockTransport`, injected by replacing the `httpx` name as imported
into `http_transport.py` (patch-where-imported, per docs/claude-roles/CLAUDE-CODER.md): that
module does `import httpx`, so swapping the `httpx` attribute on the
*module object* redirects `httpx.AsyncClient(...)` calls made from inside
`dispatch_http` to a stand-in, without touching the real `httpx` module used
anywhere else in the process.

No database is needed for the http_transport/dispatch_operation tests
(`ApiWrapper`/`HttpOperation` are plain attribute containers, mirroring
test_cli_wrapper_sandbox.py). `dispatch_wrapper_tool` DOES need a real DB
(wrapper/operation resolution + the real `get_or_refresh_token` OAuth path),
so it uses the same transactional-session harness as test_manual_wrapper.py.
"""

import json
import os
import types
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.api_wrappers.http_transport as http_transport_mod
from backend.api_wrappers.cli_transport import WrapperDispatchError as CliDispatchError
from backend.api_wrappers.http_transport import WrapperDispatchError as HttpDispatchError
from backend.api_wrappers.http_transport import _norm_key, dispatch_http
from backend.api_wrappers.operations import HttpOperation, OperationParameter
from backend.api_wrappers.runtime import (
    DispatchResult,
    WrapperDispatchError,
    dispatch_operation,
    dispatch_wrapper_tool,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import McpServer
from backend.db.models.identity import User
from backend.oauth.consent import OAuthConsentRequired
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Function-scoped: rolled-back transaction per test
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wrapper(
    *, base_url: str = "https://api.example.com", token_injection: dict | None = None
) -> ApiWrapper:
    """A plain (never-persisted) HTTP ApiWrapper attribute container."""
    return ApiWrapper(
        id=uuid.uuid4(),
        mcp_server_id=uuid.uuid4(),
        transport="http",
        base_config={"base_url": base_url},
        token_injection=token_injection if token_injection is not None else {},
        operations=[],
        cli_extra_env=None,
    )


def _http_op(**kwargs) -> HttpOperation:
    defaults: dict = {"name": "op", "method": "GET", "path": "/items", "parameters": []}
    defaults.update(kwargs)
    return HttpOperation(**defaults)


class _Captured:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []


def _handler_factory(
    *,
    status_code: int = 200,
    json_body=None,
    text_body: str | None = None,
    captured: _Captured | None = None,
):
    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.requests.append(request)
        if json_body is not None:
            return httpx.Response(status_code, json=json_body)
        if text_body is not None:
            return httpx.Response(status_code, text=text_body)
        return httpx.Response(status_code, json={})

    return handler


def _mock_httpx(monkeypatch, handler) -> None:
    """Patch http_transport's `httpx` name to a stand-in whose AsyncClient
    routes through httpx.MockTransport(handler).

    Patches the module-level name as *imported into http_transport.py*, not
    the global `httpx` module, so nothing else in the process is affected.
    """
    real_async_client = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs.pop("timeout", None)
        return real_async_client(transport=httpx.MockTransport(handler))

    fake_httpx = types.SimpleNamespace(AsyncClient=_factory)
    monkeypatch.setattr(http_transport_mod, "httpx", fake_httpx)


async def _make_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_server_and_wrapper(
    db: AsyncSession,
    *,
    auth_type: str | None = None,
    operations: list[dict] | None = None,
) -> tuple[McpServer, ApiWrapper]:
    server = McpServer(
        display_name=f"Test Wrapper Server {uuid.uuid4().hex[:8]}",
        base_url="https://api.example.com",
        kind="wrapper",
        auth_type=auth_type,
        capability_manifest={"tools": []},
    )
    db.add(server)
    await db.flush()

    wrapper = ApiWrapper(
        mcp_server_id=server.id,
        transport="http",
        base_config={"base_url": "https://api.example.com"},
        token_injection={
            "type": "header",
            "name": "Authorization",
            "value_template": "Bearer {token}",
        },
        operations=operations or [],
    )
    db.add(wrapper)
    await db.flush()
    return server, wrapper


# ---------------------------------------------------------------------------
# _norm_key — pure function
# ---------------------------------------------------------------------------


class TestNormKey:
    def test_snake_case(self):
        assert _norm_key("calendar_id") == "calendarid"

    def test_camel_case(self):
        assert _norm_key("calendarId") == "calendarid"

    def test_kebab_upper(self):
        assert _norm_key("CALENDAR-ID") == "calendarid"

    def test_all_three_forms_collide(self):
        """The exact scenario this guards: an LLM emits snake_case for a
        camelCase param, or a hyphenated variant — all three must normalise
        to the same canonical key."""
        assert _norm_key("calendar_id") == _norm_key("calendarId") == _norm_key("CALENDAR-ID")


# ---------------------------------------------------------------------------
# dispatch_http — param placement + arg-name normalisation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDispatchHttpParamPlacement:
    async def test_path_param_substituted_via_norm_key(self, monkeypatch):
        """Headline #norm-bug regression: caller supplies snake_case
        `calendar_id`; the operation's path placeholder is camelCase
        `{calendarId}`. _norm_key must bridge the two so the placeholder
        gets substituted, not left dangling in the URL."""
        captured = _Captured()
        _mock_httpx(monkeypatch, _handler_factory(json_body={"ok": True}, captured=captured))
        wrapper = _wrapper()
        op = _http_op(
            path="/calendars/{calendarId}/events",
            parameters=[OperationParameter(name="calendarId", param_in="path")],
        )

        result = await dispatch_http(wrapper, op, {"calendar_id": "cal-abc123"}, access_token=None)

        assert result == {"ok": True}
        assert len(captured.requests) == 1
        req = captured.requests[0]
        assert req.url.path == "/calendars/cal-abc123/events"
        assert "{calendarId}" not in str(req.url)

    async def test_query_param_placement(self, monkeypatch):
        captured = _Captured()
        _mock_httpx(monkeypatch, _handler_factory(json_body={}, captured=captured))
        wrapper = _wrapper()
        op = _http_op(parameters=[OperationParameter(name="q", param_in="query")])

        await dispatch_http(wrapper, op, {"q": "hello world"}, access_token=None)

        req = captured.requests[0]
        assert req.url.params["q"] == "hello world"
        assert req.content in (b"", None)

    async def test_body_param_placement(self, monkeypatch):
        captured = _Captured()
        _mock_httpx(monkeypatch, _handler_factory(json_body={}, captured=captured))
        wrapper = _wrapper()
        op = _http_op(method="POST", parameters=[OperationParameter(name="title", param_in="body")])

        await dispatch_http(wrapper, op, {"title": "my item"}, access_token=None)

        req = captured.requests[0]
        assert json.loads(req.content) == {"title": "my item"}
        assert "title" not in req.url.params

    async def test_header_param_placement(self, monkeypatch):
        captured = _Captured()
        _mock_httpx(monkeypatch, _handler_factory(json_body={}, captured=captured))
        wrapper = _wrapper()
        op = _http_op(parameters=[OperationParameter(name="X-Custom", param_in="header")])

        await dispatch_http(wrapper, op, {"X-Custom": "val123"}, access_token=None)

        req = captured.requests[0]
        assert req.headers["x-custom"] == "val123"

    async def test_missing_optional_param_is_skipped(self, monkeypatch):
        captured = _Captured()
        _mock_httpx(monkeypatch, _handler_factory(json_body={}, captured=captured))
        wrapper = _wrapper()
        op = _http_op(parameters=[OperationParameter(name="q", param_in="query", required=False)])

        await dispatch_http(wrapper, op, {}, access_token=None)

        req = captured.requests[0]
        assert "q" not in req.url.params


@pytest.mark.asyncio
class TestDispatchHttpTokenInjection:
    async def test_token_injected_as_bearer_header(self, monkeypatch):
        captured = _Captured()
        _mock_httpx(monkeypatch, _handler_factory(json_body={}, captured=captured))
        wrapper = _wrapper(
            token_injection={
                "type": "header",
                "name": "Authorization",
                "value_template": "Bearer {token}",
            }
        )
        op = _http_op()

        await dispatch_http(wrapper, op, {}, access_token="secret-tok")

        req = captured.requests[0]
        assert req.headers["authorization"] == "Bearer secret-tok"

    async def test_no_access_token_skips_injection_even_if_declared(self, monkeypatch):
        captured = _Captured()
        _mock_httpx(monkeypatch, _handler_factory(json_body={}, captured=captured))
        wrapper = _wrapper(token_injection={"type": "header", "name": "Authorization"})
        op = _http_op()

        await dispatch_http(wrapper, op, {}, access_token=None)

        req = captured.requests[0]
        assert "authorization" not in req.headers

    async def test_non_header_injection_type_ignored(self, monkeypatch):
        captured = _Captured()
        _mock_httpx(monkeypatch, _handler_factory(json_body={}, captured=captured))
        wrapper = _wrapper(token_injection={"type": "env_var", "name": "FOO_TOKEN"})
        op = _http_op()

        await dispatch_http(wrapper, op, {}, access_token="secret-tok")

        req = captured.requests[0]
        assert "foo_token" not in req.headers
        assert "authorization" not in req.headers


# ---------------------------------------------------------------------------
# dispatch_http — 4xx/5xx handling (no retry) + response parsing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDispatchHttpErrorHandling:
    async def test_4xx_raises_wrapper_dispatch_error_not_retried(self, monkeypatch):
        captured = _Captured()
        _mock_httpx(
            monkeypatch, _handler_factory(status_code=404, text_body="not found", captured=captured)
        )
        wrapper = _wrapper()
        op = _http_op()

        with pytest.raises(HttpDispatchError, match="404"):
            await dispatch_http(wrapper, op, {}, access_token=None)

        # 4xx is definitive — exactly one attempt, no retry loop.
        assert len(captured.requests) == 1

    async def test_5xx_raises_wrapper_dispatch_error(self, monkeypatch):
        captured = _Captured()
        _mock_httpx(
            monkeypatch, _handler_factory(status_code=500, text_body="boom", captured=captured)
        )
        wrapper = _wrapper()
        op = _http_op()

        with pytest.raises(HttpDispatchError, match="500"):
            await dispatch_http(wrapper, op, {}, access_token=None)

        assert len(captured.requests) == 1

    async def test_connection_failure_wrapped(self, monkeypatch):
        def handler(request: httpx.Request):
            raise httpx.ConnectError("connection refused", request=request)

        _mock_httpx(monkeypatch, handler)
        wrapper = _wrapper()
        op = _http_op()

        with pytest.raises(HttpDispatchError, match="HTTP request failed"):
            await dispatch_http(wrapper, op, {}, access_token=None)


@pytest.mark.asyncio
class TestDispatchHttpResponseParsing:
    async def test_json_response_parsed(self, monkeypatch):
        _mock_httpx(monkeypatch, _handler_factory(json_body={"items": [1, 2, 3]}))
        wrapper = _wrapper()
        op = _http_op()

        result = await dispatch_http(wrapper, op, {}, access_token=None)

        assert result == {"items": [1, 2, 3]}

    async def test_empty_response_returns_empty_dict(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(204)

        _mock_httpx(monkeypatch, handler)
        wrapper = _wrapper()
        op = _http_op()

        result = await dispatch_http(wrapper, op, {}, access_token=None)

        assert result == {}

    async def test_non_json_response_wrapped_as_output(self, monkeypatch):
        _mock_httpx(monkeypatch, _handler_factory(text_body="plain text, not json"))
        wrapper = _wrapper()
        op = _http_op()

        result = await dispatch_http(wrapper, op, {}, access_token=None)

        assert result == {"output": "plain text, not json"}


# ---------------------------------------------------------------------------
# runtime.dispatch_operation — transport branching, never raises
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDispatchOperationBranching:
    async def test_http_transport_branch_success(self):
        wrapper = _wrapper()
        op_dict = _http_op().model_dump()

        with patch(
            "backend.api_wrappers.runtime.dispatch_http",
            new=AsyncMock(return_value={"ok": True}),
        ) as mock_dispatch:
            result = await dispatch_operation(wrapper, op_dict, {}, access_token=None)

        assert isinstance(result, DispatchResult)
        assert result.success is True
        assert result.response == {"ok": True}
        assert result.error_message is None
        mock_dispatch.assert_awaited_once()

    async def test_http_transport_error_wrapped_into_dispatch_result(self):
        wrapper = _wrapper()
        op_dict = _http_op().model_dump()

        with patch(
            "backend.api_wrappers.runtime.dispatch_http",
            new=AsyncMock(side_effect=HttpDispatchError("HTTP 404 from https://x: nope")),
        ):
            result = await dispatch_operation(wrapper, op_dict, {}, access_token=None)

        assert result.success is False
        assert result.response is None
        assert "404" in result.error_message

    async def test_cli_transport_branch_success(self):
        wrapper = _wrapper()
        wrapper.transport = "cli_subprocess"
        op_dict = {"name": "op", "subcommand": [], "parameters": []}

        with patch(
            "backend.api_wrappers.runtime.dispatch_cli",
            new=AsyncMock(return_value={"out": 1}),
        ) as mock_dispatch:
            result = await dispatch_operation(wrapper, op_dict, {}, access_token=None)

        assert result.success is True
        assert result.response == {"out": 1}
        mock_dispatch.assert_awaited_once()

    async def test_cli_transport_error_wrapped_into_dispatch_result(self):
        wrapper = _wrapper()
        wrapper.transport = "cli_subprocess"
        op_dict = {"name": "op", "subcommand": [], "parameters": []}

        with patch(
            "backend.api_wrappers.runtime.dispatch_cli",
            new=AsyncMock(side_effect=CliDispatchError("exited with code 3: boom")),
        ):
            result = await dispatch_operation(wrapper, op_dict, {}, access_token=None)

        assert result.success is False
        assert result.error_message == "exited with code 3: boom"

    async def test_unknown_transport_does_not_raise_returns_failed_result(self):
        """dispatch_operation's own docstring: 'Never raises; errors are
        captured in DispatchResult.error_message.' An unknown transport value
        raises WrapperDispatchError *internally*, but that class is caught by
        dispatch_operation's own except clause (it's in the same module) —
        so the caller sees a failed DispatchResult, not an exception."""
        wrapper = _wrapper()
        wrapper.transport = "carrier-pigeon"
        op_dict = _http_op().model_dump()

        result = await dispatch_operation(wrapper, op_dict, {}, access_token=None)

        assert result.success is False
        assert result.response is None
        assert "Unknown transport" in result.error_message
        assert "carrier-pigeon" in result.error_message

    async def test_latency_ms_is_recorded(self):
        wrapper = _wrapper()
        op_dict = _http_op().model_dump()

        with patch(
            "backend.api_wrappers.runtime.dispatch_http",
            new=AsyncMock(return_value={}),
        ):
            result = await dispatch_operation(wrapper, op_dict, {}, access_token=None)

        assert isinstance(result.latency_ms, int)
        assert result.latency_ms >= 0


# ---------------------------------------------------------------------------
# runtime.dispatch_wrapper_tool — wrapper/operation resolution + OAuth flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDispatchWrapperTool:
    async def test_unknown_operation_raises(self, db):
        user = await _make_user(db)
        server, _wrapper_row = await _make_server_and_wrapper(
            db, operations=[_http_op(name="known-op").model_dump()]
        )

        with pytest.raises(WrapperDispatchError, match="not found"):
            await dispatch_wrapper_tool(db, user.id, server, "unknown-op", {})

    async def test_no_wrapper_row_for_server_raises(self, db):
        user = await _make_user(db)
        server = McpServer(
            display_name=f"No Wrapper Attached {uuid.uuid4().hex[:8]}",
            base_url="https://x.example.com",
            kind="native_mcp",
        )
        db.add(server)
        await db.flush()

        with pytest.raises(WrapperDispatchError, match="No api_wrappers row"):
            await dispatch_wrapper_tool(db, user.id, server, "op", {})

    async def test_oauth_no_token_raises_consent_required(self, db):
        user = await _make_user(db)
        server, _wrapper_row = await _make_server_and_wrapper(
            db, auth_type="oauth", operations=[_http_op(name="op").model_dump()]
        )

        with pytest.raises(OAuthConsentRequired) as excinfo:
            await dispatch_wrapper_tool(db, user.id, server, "op", {})

        assert excinfo.value.mcp_server_id == server.id
        assert excinfo.value.reason == "initial"

    async def test_success_calls_dispatch_operation_and_returns_response(self, db):
        user = await _make_user(db)
        server, _wrapper_row = await _make_server_and_wrapper(
            db, auth_type=None, operations=[_http_op(name="op").model_dump()]
        )

        with patch(
            "backend.api_wrappers.runtime.dispatch_operation",
            new=AsyncMock(
                return_value=DispatchResult(
                    success=True, response={"x": 1}, latency_ms=5, error_message=None
                )
            ),
        ) as mock_dispatch:
            result = await dispatch_wrapper_tool(db, user.id, server, "op", {"a": 1})

        assert result == {"x": 1}
        mock_dispatch.assert_awaited_once()
        # access_token propagated as None since auth_type is not "oauth"
        _, _, _, access_token_arg = mock_dispatch.call_args.args
        assert access_token_arg is None

    async def test_dispatch_failure_raises_wrapper_dispatch_error(self, db):
        user = await _make_user(db)
        server, _wrapper_row = await _make_server_and_wrapper(
            db, auth_type=None, operations=[_http_op(name="op").model_dump()]
        )

        with patch(
            "backend.api_wrappers.runtime.dispatch_operation",
            new=AsyncMock(
                return_value=DispatchResult(
                    success=False, response=None, latency_ms=5, error_message="boom"
                )
            ),
        ):
            with pytest.raises(WrapperDispatchError, match="boom"):
                await dispatch_wrapper_tool(db, user.id, server, "op", {})
