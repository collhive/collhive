"""Integration tests for AI-assisted API-wrapper operation discovery.

Targets:
  - backend/admin_agent/wrapper_discovery.py: discover_from_url, discover_from_cli_help,
    discover_single_operation, and the internal _fetch_and_extract/_llm_extract helpers.
  - backend/api/admin/api_wrappers.py: POST /discover and POST /discover-operation.

Two external seams are mocked, never the discovery logic itself:
  1. The LLM — `run_agent_with_retry_fallback` (and `resolve_model`) as imported into
     wrapper_discovery.py are patched directly, mirroring the established pattern
     in test_llm_call_hygiene.py (patch resolve_model -> AsyncMock(MagicMock()),
     patch run_agent_with_retry_fallback -> an async side_effect returning a MagicMock whose
     `.output` is the canned DiscoveryResult/DiscoveredOperation). This exercises the
     real fetch -> prompt-build -> parse-into-operations logic without touching
     pydantic-ai/Agent internals or a real model.
  2. The page fetch — `httpx` as imported into wrapper_discovery.py is patched to a
     stand-in whose AsyncClient routes through httpx.MockTransport(handler), per the
     patch-where-imported pattern in test_http_wrapper_dispatch.py. No real network.

No database write path is under test here beyond system_config lookups, so most
tests use the plain transactional `db` fixture (mirrors test_manual_wrapper.py).
"""

import os
import types
import uuid
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.admin_agent.wrapper_discovery as wrapper_discovery
from backend.admin_agent.wrapper_discovery import (
    DiscoveredOperation,
    DiscoveryResult,
    discover_from_cli_help,
    discover_from_url,
    discover_single_operation,
)
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.integration.conftest import _current_test_session, make_actor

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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


def _make_app(user: User):
    """Return a FastAPI app with auth dependencies wired to a fixed test user."""
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return app


async def _seed_admin_agent_model(db: AsyncSession) -> LlmModel:
    """Create a provider/model and point system_config.admin_agent_model_id at it."""
    provider = LlmProvider(
        kind="openai_compatible", name=f"prov-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id,
        model_identifier="test-model",
        display_name="Test Model",
    )
    db.add(model)
    await db.flush()
    config = await db.get(SystemConfig, 1)
    if config is None:
        config = SystemConfig(id=1, platform_version="0.0.0")
        db.add(config)
    await db.flush()
    await set_system_models(db, "admin_agent", model.id)
    return model


def _mock_llm(
    monkeypatch, output: DiscoveryResult | DiscoveredOperation, *, calls: list | None = None
):
    """Patch resolve_model + run_agent_with_retry_fallback as imported into wrapper_discovery.py.

    Mirrors test_llm_call_hygiene.py's pattern: resolve_model becomes a no-op
    AsyncMock, the pydantic-ai `Agent` constructor becomes a MagicMock (so it
    never tries to parse a real model id / build a real provider client from
    the MagicMock model resolve_model hands back), and run_agent_with_retry_fallback
    becomes an async fake returning a MagicMock whose `.output` is the canned
    result — so the real fetch -> prompt-build -> parse pipeline runs, but no
    pydantic-ai Agent internals or real model/provider are touched.
    """

    async def _fake_run(agent, prompt, **kwargs):
        if calls is not None:
            calls.append({"prompt": prompt, "kwargs": kwargs})
        fake_result = MagicMock()
        fake_result.output = output
        return fake_result

    monkeypatch.setattr(wrapper_discovery, "resolve_model", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(wrapper_discovery, "Agent", MagicMock())
    monkeypatch.setattr(wrapper_discovery, "run_agent_with_retry_fallback", _fake_run)


def _mock_httpx(monkeypatch, handler) -> None:
    """Patch wrapper_discovery's `httpx` name to route AsyncClient through a MockTransport.

    Patch-where-imported (docs/claude-roles/CLAUDE-CODER.md): wrapper_discovery.py does
    `import httpx`, so we swap the module-level name it sees, not the real global httpx
    module.
    """
    real_async_client = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs.pop("timeout", None)
        kwargs.pop("follow_redirects", None)
        return real_async_client(transport=httpx.MockTransport(handler))

    fake_httpx = types.SimpleNamespace(AsyncClient=_factory)
    monkeypatch.setattr(wrapper_discovery, "httpx", fake_httpx)


def _html_handler(pages: dict[str, str]):
    """Return an httpx.MockTransport handler serving canned HTML per exact URL."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in pages:
            return httpx.Response(200, text=pages[url], headers={"content-type": "text/html"})
        return httpx.Response(404, text="not found")

    return handler


def _sample_op() -> DiscoveredOperation:
    """Fresh DiscoveredOperation per call — DiscoveredOperation is a mutable pydantic
    model and discover_single_operation mutates `.name` in place, so a single shared
    module-level instance would leak state between tests."""
    return DiscoveredOperation(
        name="list-items",
        description="List items",
        method="GET",
        path="/items",
        parameters=[],
    )


# ===========================================================================
# discover_from_cli_help — no fetch involved, simplest path
# ===========================================================================


@pytest.mark.asyncio
async def test_discover_from_cli_help_returns_llm_operations(db, monkeypatch):
    """Freeform (non-JSON) --help text with an admin model configured returns
    the operations the (mocked) LLM extracted."""
    await _seed_admin_agent_model(db)
    canned = DiscoveryResult(
        operations=[
            _sample_op(),
            DiscoveredOperation(
                name="create-item",
                description="Create an item",
                subcommand="items create",
                args_template="--name {name}",
            ),
        ]
    )
    calls: list = []
    _mock_llm(monkeypatch, canned, calls=calls)

    result = await discover_from_cli_help(
        "Usage: mycli items [list|create]\n  --name NAME  item name",
        db,
    )

    assert isinstance(result, DiscoveryResult)
    assert [op.name for op in result.operations] == ["list-items", "create-item"]
    assert len(calls) == 1
    # the raw help text reached the prompt
    assert "mycli items" in calls[0]["prompt"]


@pytest.mark.asyncio
async def test_discover_from_cli_help_structured_json_skips_llm(db, monkeypatch):
    """A structured JSON --help payload is parsed directly and never reaches the LLM."""
    await _seed_admin_agent_model(db)
    calls: list = []
    _mock_llm(monkeypatch, DiscoveryResult(operations=[]), calls=calls)

    help_json = (
        '{"commands": [{"name": "list drives", "description": "List drives", '
        '"flags": [{"name": "--query", "description": "filter", "required": false}]}]}'
    )
    result = await discover_from_cli_help(help_json, db)

    assert len(result.operations) == 1
    assert result.operations[0].name == "list-drives"
    assert result.operations[0].subcommand == "list drives"
    assert calls == [], "structured JSON help should short-circuit before the LLM call"


@pytest.mark.asyncio
async def test_discover_from_cli_help_400_when_model_unset(db, monkeypatch):
    """No system_config row / no admin_agent_model_id -> ValueError (freeform text,
    since it can't be parsed as structured JSON and must fall through to the LLM)."""
    # No _seed_admin_agent_model call: system_config either absent or unset.
    _mock_llm(monkeypatch, DiscoveryResult(operations=[]))

    with pytest.raises(ValueError, match="Studio Assistant model is not configured"):
        await discover_from_cli_help("Usage: mycli --help (freeform, not JSON)", db)


# ===========================================================================
# discover_from_url — fetch (mocked httpx) + LLM (mocked agent)
# ===========================================================================


@pytest.mark.asyncio
async def test_discover_from_url_fetches_then_extracts(db, monkeypatch):
    await _seed_admin_agent_model(db)
    canned = DiscoveryResult(operations=[_sample_op()])
    calls: list = []
    _mock_llm(monkeypatch, canned, calls=calls)
    _mock_httpx(
        monkeypatch,
        _html_handler(
            {
                "https://docs.example.com/api": (
                    "<html><body><h1>List Items</h1>"
                    "<p>GET /items returns all items UNIQUE_MARKER_TOKEN</p>"
                    "</body></html>"
                )
            }
        ),
    )

    result = await discover_from_url("https://docs.example.com/api", "http", False, db)

    assert result.operations == [_sample_op()]
    assert len(calls) == 1
    # the fetched page content reached the agent prompt
    assert "UNIQUE_MARKER_TOKEN" in calls[0]["prompt"]
    assert "https://docs.example.com/api" in calls[0]["prompt"]


@pytest.mark.asyncio
async def test_discover_from_url_400_when_model_unset(db, monkeypatch):
    """A successful fetch (so the code reaches _llm_extract) with no admin_agent_model_id
    configured -> ValueError. (An unreachable-page fetch short-circuits BEFORE this guard —
    see test_discover_from_url_unreachable_returns_empty_with_note — so this test deliberately
    serves real content to exercise the guard itself.)"""
    # No _seed_admin_agent_model call: system_config either absent or unset.
    calls: list = []
    _mock_llm(monkeypatch, DiscoveryResult(operations=[]), calls=calls)
    _mock_httpx(
        monkeypatch,
        _html_handler({"https://docs.example.com/api": "<html><body>docs content</body></html>"}),
    )

    with pytest.raises(ValueError, match="Studio Assistant model is not configured"):
        await discover_from_url("https://docs.example.com/api", "http", False, db)
    assert calls == []


@pytest.mark.asyncio
async def test_discover_from_url_unreachable_returns_empty_with_note(db, monkeypatch):
    """A page that can never be fetched (e.g. 404) yields no operations and a note,
    and never calls the LLM — pinning the actual (non-500) behaviour."""
    await _seed_admin_agent_model(db)
    calls: list = []
    _mock_llm(monkeypatch, DiscoveryResult(operations=[]), calls=calls)
    _mock_httpx(monkeypatch, _html_handler({}))  # every URL 404s

    result = await discover_from_url("https://docs.example.com/missing", "http", False, db)

    assert result.operations == []
    assert any("Could not fetch" in n for n in result.notes)
    assert calls == [], "an empty fetch result should short-circuit before the LLM call"


# ===========================================================================
# discover_single_operation — with and without a grounding URL
# ===========================================================================


@pytest.mark.asyncio
async def test_discover_single_operation_forces_name(db, monkeypatch):
    """The model's returned name is always overwritten with the requested operation_name."""
    await _seed_admin_agent_model(db)
    # LLM (mis)returns a different name; code must force it back.
    canned_op = DiscoveredOperation(
        name="totally-different-name",
        description="Gets a calendar event",
        method="GET",
        path="/calendars/{calendarId}/events/{eventId}",
    )
    _mock_llm(monkeypatch, canned_op)

    op = await discover_single_operation(
        operation_name="get-event",
        base_url="https://www.googleapis.com/calendar/v3",
        transport="http",
        api_name="Google Calendar",
        hint=None,
        url=None,
        db=db,
    )

    assert op.name == "get-event"
    assert op.method == "GET"
    assert op.path == "/calendars/{calendarId}/events/{eventId}"


@pytest.mark.asyncio
async def test_discover_single_operation_with_url_grounds_prompt(db, monkeypatch):
    """When a docs URL is supplied, the fetched page text is included in the prompt."""
    await _seed_admin_agent_model(db)
    calls: list = []
    _mock_llm(monkeypatch, _sample_op(), calls=calls)
    _mock_httpx(
        monkeypatch,
        _html_handler(
            {
                "https://docs.example.com/ops/get-event": (
                    "<html><body>GROUNDING_MARKER_TEXT</body></html>"
                )
            }
        ),
    )

    op = await discover_single_operation(
        operation_name="get-event",
        base_url="https://api.example.com",
        transport="http",
        api_name="Example API",
        hint="event lookups only",
        url="https://docs.example.com/ops/get-event",
        db=db,
    )

    assert op.name == "get-event"  # still forced
    assert len(calls) == 1
    assert "GROUNDING_MARKER_TEXT" in calls[0]["prompt"]
    assert "event lookups only" in calls[0]["prompt"]  # hint reached the prompt too


@pytest.mark.asyncio
async def test_discover_single_operation_400_when_model_unset(db, monkeypatch):
    """No system_config row / no admin_agent_model_id -> ValueError, no fetch/LLM attempted."""
    calls: list = []
    _mock_llm(monkeypatch, _sample_op(), calls=calls)

    with pytest.raises(ValueError, match="Studio Assistant model is not configured"):
        await discover_single_operation(
            operation_name="get-event",
            base_url="https://api.example.com",
            transport="http",
            api_name=None,
            hint=None,
            url=None,
            db=db,
        )
    assert calls == []


# ===========================================================================
# Endpoints — admin-auth-gated, driven via httpx.ASGITransport
# ===========================================================================


@pytest.mark.asyncio
async def test_discover_endpoint_success(db, monkeypatch):
    await _seed_admin_agent_model(db)
    user = await _make_admin_user(db)
    _mock_llm(monkeypatch, DiscoveryResult(operations=[_sample_op()]))
    _mock_httpx(
        monkeypatch,
        _html_handler({"https://docs.example.com/api": "<html><body>docs</body></html>"}),
    )
    app = _make_app(user)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers/discover",
            json={
                "transport": "http",
                "source_type": "url",
                "url": "https://docs.example.com/api",
                "follow_links": False,
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [op["name"] for op in body["operations"]] == ["list-items"]


@pytest.mark.asyncio
async def test_discover_endpoint_422_when_model_unset(db):
    """PINS actual behaviour: the /discover endpoint's ValueError handler maps to
    422 (HTTP_422_UNPROCESSABLE_ENTITY), NOT 400 — unlike /discover-operation below,
    which does return 400. Both might be expected to answer "400 if model unset", but the
    source (backend/api/admin/api_wrappers.py discover_operations) catches ValueError
    from discover_from_url/discover_from_cli_help and re-raises as 422. The test pins
    what the source does.
    """
    user = await _make_admin_user(db)
    # No _seed_admin_agent_model: system_config either absent or admin_agent_model_id unset.
    app = _make_app(user)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers/discover",
            json={
                "transport": "cli_subprocess",
                "source_type": "cli_help",
                "cli_help_output": "freeform non-json help text",
            },
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_discover_operation_endpoint_success(db, monkeypatch):
    await _seed_admin_agent_model(db)
    user = await _make_admin_user(db)
    _mock_llm(monkeypatch, _sample_op())
    app = _make_app(user)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers/discover-operation",
            json={
                "operation_name": "list-items",
                "base_url": "https://api.example.com",
                "transport": "http",
                "api_name": "Example API",
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == "list-items"


@pytest.mark.asyncio
async def test_discover_operation_endpoint_400_when_model_unset(db):
    """The /discover-operation endpoint DOES map ValueError -> 400."""
    user = await _make_admin_user(db)
    app = _make_app(user)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers/discover-operation",
            json={
                "operation_name": "list-items",
                "base_url": "https://api.example.com",
                "transport": "http",
            },
        )

    assert resp.status_code == 400, resp.text
    assert "Studio Assistant model is not configured" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_discover_endpoint_requires_admin_auth(db):
    """Without the admin-user override, the route is unauthenticated -> 401/403, not 200."""
    app = create_app()  # no dependency_overrides at all

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers/discover",
            json={
                "transport": "cli_subprocess",
                "source_type": "cli_help",
                "cli_help_output": "some help text",
            },
        )

    assert resp.status_code in (401, 403), resp.text
