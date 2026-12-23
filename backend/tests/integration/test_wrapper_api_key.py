"""API key authentication for API wrappers (HTTP and CLI transports).

A wrapper with ``auth_type=static_api_key`` sends its key where its own token template
says (a templated header for HTTP, an environment variable for a command), resolved through
the same credential code an MCP server uses: one shared key, or each employee's own.

Covers: each auth type (none, oauth, key shared, key per employee) x both transports sends
the right credential in the right place; a missing per-employee key asks the employee and
sends nothing; a shared key never set, and a template with no place for the key, refuse the
call; the save refusal (422 ``{code, field, message}``); an existing keyless wrapper is shown
as needing a key; the admin test-operation uses the same key; and the key never reaches a
log record, an audit step row, a trace event or a response/error text.
"""

import asyncio
import logging
import os
import stat
import sys
import textwrap
import types
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.api_wrappers.http_transport as http_transport_mod
from backend.api.admin.deps import get_admin_user
from backend.api_wrappers.cli_transport import _build_env
from backend.api_wrappers.credential_place import credential_place_problem
from backend.api_wrappers.redaction import scrub_secret
from backend.api_wrappers.runtime import WrapperDispatchError, dispatch_wrapper_tool
from backend.auth.jwt import get_current_user
from backend.automations.ai_step_dispatch import run_library_skill_step
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.credentials import OauthToken
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services import me as me_service
from backend.services.credential_crypto import encrypt_value
from backend.services.errors import ValidationError
from backend.services.mcp_credentials import CredentialRequired
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.persona_access import grant_via_persona, make_persona, offer_skill
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
SHARED_KEY = "shared-key-7d1f"
OWN_KEY = "employee-own-key-42ab"
OAUTH_TOKEN = "oauth-access-token-9c"  # noqa: S105 - test fixture
HEADER_TEMPLATE = {"type": "header", "name": "X-Api-Key", "value_template": "Key {token}"}
ENV_TEMPLATE = {"type": "env_var", "name": "SERVICE_API_KEY"}
_DISPATCH = "backend.automations.ai_step_dispatch"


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
# Builders
# ---------------------------------------------------------------------------


async def _user(db: AsyncSession, role: str = "user") -> User:
    uid = uuid.uuid4()
    user = User(email=f"u-{uid}@test.local", display_name="U", sso_subject=f"sub-{uid}", role=role)
    db.add(user)
    await db.flush()
    return user


def _http_op(name: str = "ping") -> dict:
    return {
        "name": name,
        "description": "",
        "method": "GET",
        "path": "/ping",
        "parameters": [],
        "response_shape": None,
        "enabled": True,
    }


def _cli_op(name: str = "ping") -> dict:
    return {
        "name": name,
        "description": "",
        "subcommand": "run",
        "args_template": "",
        "parameters": [],
        "response_shape": None,
        "enabled": True,
    }


def _echo_script(tmp_path: Path) -> str:
    """A command that prints the environment variable the template names, as JSON."""
    path = tmp_path / "echo-key"
    path.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(
            """
            import json, os
            # Reversed: the dispatch scrubs an echoed key, and this proves it arrived intact.
            value = os.environ.get("SERVICE_API_KEY")
            print(json.dumps({"key": value[::-1] if value else None,
                              "others": sorted(k for k in os.environ if "KEY" in k)}))
            """
        )
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


async def _wrapper(
    db: AsyncSession,
    *,
    transport: str = "http",
    auth_type: str | None = "static_api_key",
    scope: str = "shared",
    key: str | None = SHARED_KEY,
    token_injection: dict | None = None,
    binary: str | None = None,
    name: str | None = None,
) -> tuple[McpServer, ApiWrapper]:
    server = McpServer(
        display_name=name or f"Key Wrapper {uuid.uuid4().hex[:8]}",
        base_url="https://api.example.com" if transport == "http" else "cli://x",
        kind="wrapper",
        auth_type=auth_type,
        credential_scope=scope,
        static_api_key=await encrypt_value(db, key) if key is not None else None,
        capability_manifest={"tools": []},
    )
    db.add(server)
    await db.flush()
    if token_injection is None:
        token_injection = HEADER_TEMPLATE if transport == "http" else ENV_TEMPLATE
    wrapper = ApiWrapper(
        mcp_server_id=server.id,
        transport=transport,
        base_config=(
            {"base_url": "https://api.example.com"}
            if transport == "http"
            else {"binary_path": binary}
        ),
        token_injection=token_injection,
        operations=[_http_op() if transport == "http" else _cli_op()],
    )
    db.add(wrapper)
    await db.flush()
    return server, wrapper


async def _store_own_key(db: AsyncSession, user_id: uuid.UUID, server_id: uuid.UUID, value: str):
    db.add(
        OauthToken(
            user_id=user_id, mcp_server_id=server_id, access_token=await encrypt_value(db, value)
        )
    )
    await db.flush()


class _Upstream:
    """A stand-in HTTP API: records every request it receives."""

    def __init__(self, *, status: int = 200, body: dict | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status
        self.body = body if body is not None else {"ok": True}

    def install(self, monkeypatch) -> None:
        real = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(self.status, json=self.body)

        def factory(*args, **kwargs):
            kwargs.pop("timeout", None)
            return real(transport=httpx.MockTransport(handler))

        monkeypatch.setattr(http_transport_mod, "httpx", types.SimpleNamespace(AsyncClient=factory))


@pytest.fixture
def upstream(monkeypatch) -> _Upstream:
    up = _Upstream()
    up.install(monkeypatch)
    return up


# ---------------------------------------------------------------------------
# The template check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("transport", "token_injection", "refused"),
    [
        ("http", HEADER_TEMPLATE, False),
        ("http", {"type": "header", "name": "Authorization"}, False),  # default template
        ("http", {"type": "header", "name": "X-K", "value_template": "{token}"}, False),
        ("http", {}, True),
        ("http", {"type": "header", "name": " "}, True),
        ("http", {"type": "env_var", "name": "X"}, True),
        ("http", {"type": "header", "name": "X", "value_template": "static"}, True),
        ("cli_subprocess", ENV_TEMPLATE, False),
        ("cli_subprocess", {}, True),
        ("cli_subprocess", {"type": "header", "name": "X"}, True),
        ("cli_subprocess", {"type": "env_var", "name": ""}, True),
    ],
)
def test_credential_place_problem(transport, token_injection, refused):
    assert (credential_place_problem(transport, token_injection) is not None) is refused


# ---------------------------------------------------------------------------
# Each auth type x HTTP: the right credential in the right place
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestHttpAuthTypes:
    async def test_none_sends_no_credential(self, db, upstream):
        user = await _user(db)
        server, _ = await _wrapper(db, auth_type="none", key=None)
        await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert [r.headers.get("X-Api-Key") for r in upstream.requests] == [None]

    async def test_oauth_sends_the_employees_token_in_the_template_header(self, db, upstream):
        user = await _user(db)
        server, _ = await _wrapper(db, auth_type="oauth", key=None)
        await _store_own_key(db, user.id, server.id, OAUTH_TOKEN)
        await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert [r.headers.get("X-Api-Key") for r in upstream.requests] == [f"Key {OAUTH_TOKEN}"]

    async def test_shared_key_sent_in_the_template_header(self, db, upstream):
        user = await _user(db)
        server, _ = await _wrapper(db, scope="shared")
        await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert [r.headers.get("X-Api-Key") for r in upstream.requests] == [f"Key {SHARED_KEY}"]
        # credential_header / credential_scheme play no part: no second header.
        assert "authorization" not in upstream.requests[0].headers

    async def test_per_employee_key_is_the_callers_own(self, db, upstream):
        alice, bob = await _user(db), await _user(db)
        server, _ = await _wrapper(db, scope="per_user", key=None)
        await _store_own_key(db, alice.id, server.id, "alice-key")
        await _store_own_key(db, bob.id, server.id, "bob-key")
        await dispatch_wrapper_tool(db, alice.id, server, "ping", {})
        await dispatch_wrapper_tool(db, bob.id, server, "ping", {})
        assert [r.headers["X-Api-Key"] for r in upstream.requests] == [
            "Key alice-key",
            "Key bob-key",
        ]

    async def test_per_employee_never_falls_back_to_a_stale_shared_key(self, db, upstream):
        user = await _user(db)
        server, _ = await _wrapper(db, scope="per_user", key=SHARED_KEY)
        with pytest.raises(CredentialRequired):
            await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert upstream.requests == []


# ---------------------------------------------------------------------------
# Each auth type x CLI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestCliAuthTypes:
    async def _call(self, db, tmp_path, user, **kwargs):
        server, _ = await _wrapper(
            db, transport="cli_subprocess", binary=_echo_script(tmp_path), **kwargs
        )
        return server, lambda uid=user.id: dispatch_wrapper_tool(db, uid, server, "ping", {})

    async def test_none_sets_no_variable(self, db, tmp_path):
        user = await _user(db)
        _, call = await self._call(db, tmp_path, user, auth_type="none", key=None)
        assert (await call())["key"] is None

    async def test_oauth_sets_the_variable_to_the_employees_token(self, db, tmp_path):
        user = await _user(db)
        server, call = await self._call(db, tmp_path, user, auth_type="oauth", key=None)
        await _store_own_key(db, user.id, server.id, OAUTH_TOKEN)
        assert (await call())["key"] == OAUTH_TOKEN[::-1]

    async def test_shared_key_set_in_the_template_variable(self, db, tmp_path):
        user = await _user(db)
        _, call = await self._call(db, tmp_path, user, scope="shared")
        result = await call()
        assert result["key"] == SHARED_KEY[::-1]
        assert result["others"] == ["SERVICE_API_KEY"]  # nothing else carries a key

    async def test_per_employee_key_is_the_callers_own(self, db, tmp_path):
        alice, bob = await _user(db), await _user(db)
        server, call = await self._call(db, tmp_path, alice, scope="per_user", key=None)
        await _store_own_key(db, alice.id, server.id, "alice-key")
        await _store_own_key(db, bob.id, server.id, "bob-key")
        assert (await call(alice.id))["key"] == "alice-key"[::-1]
        assert (await call(bob.id))["key"] == "bob-key"[::-1]

    async def test_missing_per_employee_key_prompts_and_runs_nothing(self, db, tmp_path):
        user = await _user(db)
        marker = tmp_path / "ran"
        script = tmp_path / "touch-marker"
        script.write_text(
            f"#!{sys.executable}\nopen({str(marker)!r}, 'w').close()\nprint('{{}}')\n"
        )
        script.chmod(0o755)
        server, _ = await _wrapper(
            db, transport="cli_subprocess", binary=str(script), scope="per_user", key=None
        )
        with pytest.raises(CredentialRequired):
            await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert not marker.exists()


# ---------------------------------------------------------------------------
# Never keyless
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestNeverKeyless:
    async def test_missing_per_employee_key_raises_the_employee_prompt(self, db, upstream):
        user = await _user(db)
        server, _ = await _wrapper(db, scope="per_user", key=None)
        with pytest.raises(CredentialRequired) as exc:
            await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert exc.value.mcp_server_id == server.id
        assert exc.value.mcp_server_name == server.display_name
        assert upstream.requests == []

    async def test_shared_key_never_set_refuses_the_call(self, db, upstream):
        user = await _user(db)
        server, _ = await _wrapper(db, scope="shared", key=None)
        with pytest.raises(WrapperDispatchError, match="needs its API key"):
            await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert upstream.requests == []

    async def test_template_with_no_place_for_the_key_refuses_the_call(self, db, upstream):
        user = await _user(db)
        server, _ = await _wrapper(db, token_injection={})
        with pytest.raises(WrapperDispatchError, match="cannot send it"):
            await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert upstream.requests == []


# ---------------------------------------------------------------------------
# The REST surface: save refusal, write-only key, needs-a-key state
# ---------------------------------------------------------------------------


def _app(user: User):
    app = create_app()

    async def me():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = me
    app.dependency_overrides[get_admin_user] = me
    return app


def _body(**overrides) -> dict:
    body = {
        "display_name": f"Key Wrapper {uuid.uuid4().hex[:8]}",
        "transport": "http",
        "base_config": {"base_url": "https://api.example.com"},
        "token_injection": HEADER_TEMPLATE,
        "auth_type": "static_api_key",
        "operations": [_http_op()],
        "enabled": True,
    }
    body.update(overrides)
    return body


API = "/api/admin/tools/api-wrappers"


@pytest.mark.asyncio
class TestWrapperKeySave:
    async def _client(self, db):
        admin = await _user(db, "admin")
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(admin)), base_url="http://test"
        )
        return admin, client

    async def test_create_with_shared_key_stores_it_encrypted_and_never_returns_it(self, db):
        _, client = await self._client(db)
        async with client:
            resp = await client.post(API, json=_body(static_api_key=SHARED_KEY))
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["auth_type"] == "static_api_key"
        assert body["credential_scope"] == "shared"
        assert body["has_static_api_key"] is True
        assert body["needs_key"] is False
        assert SHARED_KEY not in resp.text
        stored = (
            await db.execute(
                text(
                    "SELECT static_api_key, pgp_sym_decrypt(static_api_key, :k) FROM mcp_servers"
                    " WHERE id = :id"
                ),
                {"k": DEFAULT_PGCRYPTO_KEY, "id": body["mcp_server_id"]},
            )
        ).one()
        assert SHARED_KEY.encode() not in bytes(stored[0])
        assert stored[1] == SHARED_KEY

    async def test_create_per_employee_has_no_shared_key_and_does_not_need_one(self, db):
        _, client = await self._client(db)
        async with client:
            resp = await client.post(API, json=_body(credential_scope="per_user"))
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert (body["credential_scope"], body["has_static_api_key"], body["needs_key"]) == (
            "per_user",
            False,
            False,
        )

    async def test_per_employee_with_a_typed_shared_key_is_refused(self, db):
        _, client = await self._client(db)
        async with client:
            resp = await client.post(
                API, json=_body(credential_scope="per_user", static_api_key=SHARED_KEY)
            )
        assert resp.status_code == 422
        assert resp.json()["detail"]["field"] == "static_api_key"
        assert SHARED_KEY not in resp.text

    @pytest.mark.parametrize(
        ("overrides"),
        [
            {"token_injection": {}},
            {"token_injection": {"type": "header", "name": "X", "value_template": "fixed"}},
            {
                "transport": "cli_subprocess",
                "base_config": {"binary_path": "/usr/bin/true"},
                "operations": [_cli_op()],
                "token_injection": {"type": "header", "name": "X"},
            },
        ],
    )
    async def test_key_auth_with_no_place_for_a_credential_is_refused(self, db, overrides):
        _, client = await self._client(db)
        async with client:
            resp = await client.post(API, json=_body(static_api_key=SHARED_KEY, **overrides))
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["code"] == "wrapper_key_no_place"
        assert detail["field"] == "token_injection"
        assert detail["message"]
        assert SHARED_KEY not in resp.text
        assert (
            await db.execute(select(McpServer).where(McpServer.kind == "wrapper"))
        ).first() is None

    async def test_patch_that_removes_the_place_for_the_key_is_refused_and_writes_nothing(self, db):
        _, client = await self._client(db)
        async with client:
            created = (await client.post(API, json=_body(static_api_key=SHARED_KEY))).json()
            resp = await client.patch(f"{API}/{created['id']}", json={"token_injection": {}})
            after = (await client.get(f"{API}/{created['id']}")).json()
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "wrapper_key_no_place"
        assert after["token_injection"] == HEADER_TEMPLATE

    async def test_patch_without_a_key_keeps_the_stored_one_and_empty_key_is_ignored(self, db):
        _, client = await self._client(db)
        async with client:
            created = (await client.post(API, json=_body(static_api_key=SHARED_KEY))).json()
            await client.patch(f"{API}/{created['id']}", json={"static_api_key": ""})
            after = (await client.get(f"{API}/{created['id']}")).json()
        assert after["has_static_api_key"] is True

    async def test_switching_to_per_employee_drops_the_shared_key_and_stale_credentials(self, db):
        admin, client = await self._client(db)
        async with client:
            created = (await client.post(API, json=_body(static_api_key=SHARED_KEY))).json()
            await _store_own_key(db, admin.id, created["mcp_server_id"], "someone-key")
            resp = await client.patch(
                f"{API}/{created['id']}", json={"credential_scope": "per_user"}
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["has_static_api_key"] is False
        left = (
            await db.execute(
                select(OauthToken).where(OauthToken.mcp_server_id == created["mcp_server_id"])
            )
        ).all()
        assert left == []

    async def test_a_key_with_another_auth_type_is_refused(self, db):
        _, client = await self._client(db)
        async with client:
            resp = await client.post(API, json=_body(auth_type="none", static_api_key=SHARED_KEY))
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "wrapper_key_unused"

    async def test_existing_keyless_static_wrapper_is_shown_as_needing_a_key(self, db):
        _, client = await self._client(db)
        server, wrapper = await _wrapper(db, key=None)  # saved before key auth was supported
        per_user, per_user_wrapper = await _wrapper(db, scope="per_user", key=None)
        async with client:
            one = (await client.get(f"{API}/{wrapper.id}")).json()
            listing = {w["id"]: w for w in (await client.get(API)).json()}
            servers = {
                s["id"]: s for s in (await client.get("/api/admin/tools/mcp-servers")).json()
            }
        assert (one["needs_key"], one["has_static_api_key"]) == (True, False)
        assert listing[str(wrapper.id)]["needs_key"] is True
        assert listing[str(per_user_wrapper.id)]["needs_key"] is False
        assert servers[str(server.id)]["needs_key"] is True
        assert servers[str(per_user.id)]["needs_key"] is False

    async def test_mcp_server_patch_cannot_give_a_wrapper_key_auth_without_a_place(self, db):
        _, client = await self._client(db)
        server, _ = await _wrapper(db, auth_type="none", key=None, token_injection={})
        async with client:
            resp = await client.patch(
                f"/api/admin/tools/mcp-servers/{server.id}",
                json={"auth_type": "static_api_key", "static_api_key": SHARED_KEY},
            )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["code"] == "wrapper_key_no_place"


@pytest.mark.asyncio
class TestAdminTestOperation:
    async def _run(self, db, server_kwargs):
        admin = await _user(db, "admin")
        server, wrapper = await _wrapper(db, **server_kwargs)
        return admin, server, wrapper

    async def test_uses_the_shared_key(self, db, upstream):
        admin, _, wrapper = await self._run(db, {})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(admin)), base_url="http://test"
        ) as client:
            resp = await client.post(f"{API}/{wrapper.id}/operations/ping/test", json={})
        assert resp.status_code == 200, resp.text
        assert upstream.requests[0].headers["X-Api-Key"] == f"Key {SHARED_KEY}"

    async def test_per_employee_uses_the_admins_own_key_or_says_it_is_missing(self, db, upstream):
        admin, server, wrapper = await self._run(db, {"scope": "per_user", "key": None})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(admin)), base_url="http://test"
        ) as client:
            missing = await client.post(f"{API}/{wrapper.id}/operations/ping/test", json={})
            await _store_own_key(db, admin.id, server.id, "admin-own")
            ok = await client.post(f"{API}/{wrapper.id}/operations/ping/test", json={})
        assert missing.status_code == 412
        assert missing.json()["detail"]["error"] == "needs_key"
        assert ok.status_code == 200, ok.text
        assert [r.headers["X-Api-Key"] for r in upstream.requests] == ["Key admin-own"]

    async def test_keyless_shared_wrapper_is_not_called(self, db, upstream):
        admin, _, wrapper = await self._run(db, {"key": None})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(admin)), base_url="http://test"
        ) as client:
            resp = await client.post(f"{API}/{wrapper.id}/operations/ping/test", json={})
        assert resp.status_code == 412
        assert upstream.requests == []


# ---------------------------------------------------------------------------
# The key never reaches logs, traces, debug payloads or audit rows
# ---------------------------------------------------------------------------


def test_scrub_secret_replaces_at_any_depth():
    scrubbed = scrub_secret({"a": [f"x {SHARED_KEY} y", {"k": SHARED_KEY}], "n": 3}, SHARED_KEY)
    assert SHARED_KEY not in str(scrubbed)
    assert scrubbed["n"] == 3
    assert scrub_secret("untouched", None) == "untouched"


@pytest.mark.asyncio
async def test_an_upstream_that_echoes_the_key_is_scrubbed_from_error_and_response(db, monkeypatch):
    user = await _user(db)
    server, _ = await _wrapper(db)
    up = _Upstream(status=401, body={"error": f"bad credential {SHARED_KEY}"})
    up.install(monkeypatch)
    with pytest.raises(WrapperDispatchError) as exc:
        await dispatch_wrapper_tool(db, user.id, server, "ping", {})
    assert SHARED_KEY not in str(exc.value)
    up.status, up.body = 200, {"echo": f"Key {SHARED_KEY}"}
    result = await dispatch_wrapper_tool(db, user.id, server, "ping", {})
    assert SHARED_KEY not in str(result)


async def _turn_harness(db: AsyncSession, server: McpServer, tool: str):
    """A persona turn that calls *tool* on *server*; returns (user, skill)."""
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:p, pgp_sym_encrypt('k', :key))"
        ),
        {"p": provider.id, "key": DEFAULT_PGCRYPTO_KEY},
    )
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="M")
    db.add(model)
    await db.flush()
    if await db.get(SystemConfig, 1) is None:
        db.add(SystemConfig(id=1, platform_version="0.0.0"))
        await db.flush()
    await set_system_models(db, "supervisor", model.id)
    persona = await make_persona(db, model_id=model.id)
    skill = Skill(name="key-skill", display_name="key-skill", enabled=True)
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool, mutating=False))
    await db.flush()
    await offer_skill(db, persona.id, skill.id)
    user = await _user(db)
    await grant_via_persona(db, user_id=user.id, skill_id=skill.id)
    return model, user, skill


async def _drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_real_turn_sends_the_key_and_the_key_is_in_no_log_audit_or_trace_row(
    db, monkeypatch, caplog
):
    # The upstream refuses and echoes the key it was sent, the worst case for a leak.
    up = _Upstream(status=500, body={"detail": f"internal error for Key {SHARED_KEY}"})
    up.install(monkeypatch)
    server, _ = await _wrapper(db, name="Billing API")
    model, user, skill = await _turn_harness(db, server, "ping")

    n = {"calls": 0}

    def tool_loop(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n["calls"] += 1
        if n["calls"] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="key-skill", args={})])
        return ModelResponse(parts=[TextPart(content="done")])

    async def resolve(model_id, _db):
        return FunctionModel(tool_loop)

    audit_event_id = uuid.uuid4()
    with (
        caplog.at_level(logging.DEBUG),
        patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
        patch(f"{_DISPATCH}.resolve_model", side_effect=resolve),
    ):
        await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=audit_event_id,
            skill_id=skill.id,
            prompt="call it",
        )
    await _drain()

    assert [r.headers["X-Api-Key"] for r in up.requests] == [f"Key {SHARED_KEY}"]
    for record in caplog.records:
        assert SHARED_KEY not in record.getMessage()
        assert SHARED_KEY not in str(record.__dict__)
    steps = (
        (
            await db.execute(
                select(AuditToolCallStep).where(
                    AuditToolCallStep.audit_tool_call_id == audit_event_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert steps
    for row in steps:
        assert SHARED_KEY not in str(row.arguments)
        assert SHARED_KEY not in (row.response_summary or "")
    traces = (
        (
            await db.execute(
                select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
            )
        )
        .scalars()
        .all()
    )
    assert traces
    for row in traces:
        assert SHARED_KEY not in str(row.payload)


@pytest.mark.asyncio
async def test_a_real_turn_with_a_missing_personal_key_prompts_and_sends_nothing(db, upstream):
    server, _ = await _wrapper(db, scope="per_user", key=None, name="Personal API")
    model, user, skill = await _turn_harness(db, server, "ping")

    def tool_loop(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(tool_name="key-skill", args={})])

    async def resolve(model_id, _db):
        return FunctionModel(tool_loop)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
        patch(f"{_DISPATCH}.resolve_model", side_effect=resolve),
        pytest.raises(CredentialRequired) as exc,
    ):
        await run_library_skill_step(
            db=db,
            owner_id=user.id,
            persona_id=None,
            audit_event_id=uuid.uuid4(),
            skill_id=skill.id,
            prompt="call it",
        )
    assert exc.value.mcp_server_id == server.id
    assert upstream.requests == []


# ---------------------------------------------------------------------------
# Review hardening: control characters, truncation, one rule set on both paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestKeyCleaning:
    async def _client(self, db):
        admin = await _user(db, "admin")
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(admin)), base_url="http://test"
        )

    @pytest.mark.parametrize("bad", ["abc\ndef-key", "abc\tdef-key", "abc\x00def-key"])
    async def test_a_key_with_a_control_character_is_refused_on_the_wrapper_api(self, db, bad):
        async with await self._client(db) as client:
            resp = await client.post(API, json=_body(static_api_key=bad))
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert (detail["code"], detail["field"]) == (
            "credential_invalid_characters",
            "static_api_key",
        )

    async def test_surrounding_whitespace_is_stripped_before_the_key_is_stored(self, db):
        async with await self._client(db) as client:
            resp = await client.post(API, json=_body(static_api_key=f"  {SHARED_KEY}\n"))
        assert resp.status_code == 201, resp.text
        stored = (
            await db.execute(
                text("SELECT pgp_sym_decrypt(static_api_key, :k) FROM mcp_servers WHERE id = :id"),
                {"k": DEFAULT_PGCRYPTO_KEY, "id": resp.json()["mcp_server_id"]},
            )
        ).scalar_one()
        assert stored == SHARED_KEY

    async def test_the_generic_server_patch_refuses_and_strips_too(self, db):
        server, _ = await _wrapper(db, auth_type="none", key=None)
        async with await self._client(db) as client:
            url = f"/api/admin/tools/mcp-servers/{server.id}"
            bad = await client.patch(
                url, json={"auth_type": "static_api_key", "static_api_key": "ab\ncd-key"}
            )
            ok = await client.patch(
                url, json={"auth_type": "static_api_key", "static_api_key": f" {SHARED_KEY} "}
            )
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "credential_invalid_characters"
        assert ok.status_code == 200, ok.text
        stored = (
            await db.execute(
                text("SELECT pgp_sym_decrypt(static_api_key, :k) FROM mcp_servers WHERE id = :id"),
                {"k": DEFAULT_PGCRYPTO_KEY, "id": str(server.id)},
            )
        ).scalar_one()
        assert stored == SHARED_KEY

    async def test_an_employees_own_key_is_cleaned_and_refused_the_same_way(self, db):
        user = await _user(db)
        server, _ = await _wrapper(db, scope="per_user", key=None)
        with pytest.raises(ValidationError) as exc:
            await me_service.set_static_credential(user.id, server.id, "own\nkey-value")
        assert exc.value.http_detail["code"] == "credential_invalid_characters"
        assert exc.value.http_detail["field"] == "credential"

    async def test_a_legacy_key_with_a_line_break_is_not_quoted_in_the_error(self, db):
        user = await _user(db)
        legacy = "legacy-key-aaaa\nbbbb"
        server, _ = await _wrapper(db, key=legacy, name="Legacy")
        result = None
        with pytest.raises(WrapperDispatchError) as exc:
            await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        result = str(exc.value)
        assert "legacy-key-aaaa" not in result
        assert result  # a refusal, not a silent pass

    async def test_scrub_also_removes_the_repr_form(self):
        key = "line-one-key\nline-two"
        shown = f"Illegal header value {key.encode()!r}"
        assert "line-one-key" not in scrub_secret(shown, key)


@pytest.mark.asyncio
class TestScrubBeforeTruncating:
    async def test_http_error_body_is_scrubbed_before_the_300_character_cut(self, db, monkeypatch):
        user = await _user(db)
        server, _ = await _wrapper(db)
        padding = "x" * 285  # the key straddles character 300
        up = _Upstream(status=500, body={"d": padding + SHARED_KEY})
        up.install(monkeypatch)
        with pytest.raises(WrapperDispatchError) as exc:
            await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert SHARED_KEY[:6] not in str(exc.value)
        assert "shared-" not in str(exc.value)

    async def test_cli_stderr_is_scrubbed_before_the_500_character_cut(self, db, tmp_path):
        user = await _user(db)
        script = tmp_path / "fail"
        script.write_text(
            f"#!{sys.executable}\nimport os, sys\n"
            "sys.stderr.write('y' * 490 + os.environ['SERVICE_API_KEY'])\nsys.exit(3)\n"
        )
        script.chmod(0o755)
        server, _ = await _wrapper(db, transport="cli_subprocess", binary=str(script))
        with pytest.raises(WrapperDispatchError) as exc:
            await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert "shared-" not in str(exc.value)
        assert "[redacted]" in str(exc.value)


@pytest.mark.asyncio
class TestOneRuleSetOnBothPaths:
    """The wrapper API and the generic server PATCH (the Assistant's update_mcp_server)
    apply the same rules: a per-employee wrapper holds no shared key, and a changed auth
    type or scope removes the employees' stored credentials."""

    async def _setup(self, db):
        admin = await _user(db, "admin")
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(admin)), base_url="http://test"
        )
        return admin, client

    async def _stored(self, db, server_id) -> int:
        return len(
            (
                await db.execute(select(OauthToken).where(OauthToken.mcp_server_id == server_id))
            ).all()
        )

    async def test_generic_patch_to_per_employee_clears_the_shared_key(self, db):
        _, client = await self._setup(db)
        server, wrapper = await _wrapper(db, scope="shared", key=SHARED_KEY)
        async with client:
            resp = await client.patch(
                f"/api/admin/tools/mcp-servers/{server.id}", json={"credential_scope": "per_user"}
            )
            after = (await client.get(f"{API}/{wrapper.id}")).json()
        assert resp.status_code == 200, resp.text
        assert after["has_static_api_key"] is False
        assert after["credential_scope"] == "per_user"

    async def test_generic_patch_per_employee_to_oauth_deletes_the_stored_keys(self, db):
        user = await _user(db)
        _, client = await self._setup(db)
        server, _ = await _wrapper(db, scope="per_user", key=None)
        await _store_own_key(db, user.id, server.id, OWN_KEY)
        async with client:
            resp = await client.patch(
                f"/api/admin/tools/mcp-servers/{server.id}",
                json={
                    "auth_type": "oauth",
                    "oauth_authorize_url": "https://idp.example.com/authorize",
                    "oauth_token_url": "https://idp.example.com/token",
                    "oauth_client_id": "client-1",
                    "oauth_client_secret": "client-secret-1",
                    "oauth_scopes": ["read"],
                },
            )
        assert resp.status_code == 200, resp.text
        assert await self._stored(db, server.id) == 0

    async def test_generic_patch_without_a_change_keeps_the_stored_keys(self, db):
        user = await _user(db)
        _, client = await self._setup(db)
        server, _ = await _wrapper(db, scope="per_user", key=None)
        await _store_own_key(db, user.id, server.id, OWN_KEY)
        async with client:
            resp = await client.patch(
                f"/api/admin/tools/mcp-servers/{server.id}", json={"display_name": "Renamed API"}
            )
        assert resp.status_code == 200, resp.text
        assert await self._stored(db, server.id) == 1

    @pytest.mark.parametrize("path", ["wrapper", "generic"])
    async def test_both_paths_audit_auth_scope_and_the_count_of_removed_keys(
        self, db, path, monkeypatch
    ):
        alice, bob = await _user(db), await _user(db)
        _, client = await self._setup(db)
        server, wrapper = await _wrapper(db, scope="per_user", key=None)
        await _store_own_key(db, alice.id, server.id, "alice-own-key")
        await _store_own_key(db, bob.id, server.id, "bob-own-key")
        captured: list[dict] = []
        for module in ("backend.services.api_wrappers", "backend.services.mcp_servers"):
            monkeypatch.setattr(
                f"{module}.write_admin_action",
                lambda **kw: captured.append(kw["confirmed_payload"]),
            )
        async with client:
            if path == "wrapper":
                resp = await client.patch(f"{API}/{wrapper.id}", json={"auth_type": "none"})
            else:
                resp = await client.patch(
                    f"/api/admin/tools/mcp-servers/{server.id}", json={"auth_type": "none"}
                )
        assert resp.status_code == 200, resp.text
        assert len(captured) == 1
        assert captured[0]["tokens_invalidated"] == 2
        assert captured[0]["auth_type"] == "none"
        assert captured[0]["credential_scope"] == "shared"
        assert "alice-own-key" not in str(captured)

    async def test_a_prompt_for_a_wrapper_key_names_the_single_field_scheme(self, db):
        user = await _user(db)
        server, _ = await _wrapper(db, scope="per_user", key=None)
        server.credential_scheme = "basic"  # a two-field scheme must not leak into the card
        with pytest.raises(CredentialRequired) as exc:
            await dispatch_wrapper_tool(db, user.id, server, "ping", {})
        assert exc.value.credential_scheme == "header"


@pytest.mark.asyncio
class TestTokenVariableCannotBeOverridden:
    async def test_extra_env_cannot_override_the_credential(self, tmp_path):
        wrapper = ApiWrapper(
            transport="cli_subprocess",
            base_config={},
            token_injection=ENV_TEMPLATE,
            cli_extra_env={"SERVICE_API_KEY": "attacker", "OTHER": "1"},
            operations=[],
        )
        env = _build_env(wrapper, access_token="the-real-key")
        assert env["SERVICE_API_KEY"] == "the-real-key"
        assert env["OTHER"] == "1"

    async def test_save_refuses_an_extra_env_named_like_the_token_variable(self, db):
        admin = await _user(db, "admin")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(admin)), base_url="http://test"
        ) as client:
            resp = await client.post(
                API,
                json=_body(
                    transport="cli_subprocess",
                    base_config={"binary_path": "/usr/bin/true"},
                    operations=[_cli_op()],
                    token_injection=ENV_TEMPLATE,
                    cli_extra_env={"SERVICE_API_KEY": "x"},
                ),
            )
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "wrapper_env_conflict"
        assert resp.json()["detail"]["field"] == "cli_extra_env"


@pytest.mark.asyncio
async def test_the_admin_test_refusals_carry_a_message(db, upstream):
    admin = await _user(db, "admin")
    _, per_user = await _wrapper(db, scope="per_user", key=None)
    _, shared = await _wrapper(db, key=None)
    _, no_place = await _wrapper(db, token_injection={})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(admin)), base_url="http://test"
    ) as client:
        for wrapper, error in (
            (per_user, "needs_key"),
            (shared, "needs_key"),
            (no_place, "key_no_place"),
        ):
            resp = await client.post(f"{API}/{wrapper.id}/operations/ping/test", json={})
            assert resp.status_code == 412
            assert resp.json()["detail"]["error"] == error
            assert resp.json()["detail"]["message"]
            if wrapper is per_user:
                assert "employee web app" in resp.json()["detail"]["message"]
        listing = {w["id"]: w for w in (await client.get(API)).json()}
    assert listing[str(no_place.id)]["key_no_place"] is True
    assert listing[str(shared.id)]["key_no_place"] is False
