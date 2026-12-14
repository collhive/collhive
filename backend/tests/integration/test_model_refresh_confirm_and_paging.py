"""What the confirm card shows is exactly what is
written; known-table rows are opt-in; list pagination; uppercase ids; the
session is not held across the provider's network calls.

Same seams as ``test_model_refresh.py``: the provider's HTTP (MockTransport)
and the credential decryption read."""

import asyncio
import contextlib
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin import agent_ws
from backend.api.admin.deps import get_admin_user
from backend.api.ws_router import PendingReplyRegistry
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.llm_discovery import discoverer
from backend.llm_discovery.schemas import DiscoveredModel
from backend.main import create_app
from backend.services import _llm_discovery
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_REAL = httpx.AsyncClient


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


@pytest.fixture
def provider_http(monkeypatch):
    state = SimpleNamespace(body={"data": []}, requests=[], handler=None)

    def handler(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        if state.handler is not None:
            return state.handler(request)
        return httpx.Response(200, json=state.body)

    def factory(*args, **kwargs):
        return _REAL(*args, transport=httpx.MockTransport(handler), **kwargs)

    async def fake_credential(db, provider_id):
        return SimpleNamespace(api_key="sk-test")

    monkeypatch.setattr(discoverer.httpx, "AsyncClient", factory)
    monkeypatch.setattr(_llm_discovery, "get_decrypted_credential", fake_credential)
    return state


def _list(*items):
    return {"data": list(items)}


ALPHA = {
    "id": "vendor/alpha",
    "context_length": 200000,
    "top_provider": {"max_completion_tokens": 64000},
    "pricing": {"prompt": "0.000003", "completion": "0.000015"},
}


async def _admin(db) -> User:
    uid = uuid.uuid4()
    u = User(email=f"u-{uid}@t.local", display_name="U", sso_subject=f"s-{uid}", role="admin")
    db.add(u)
    await db.flush()
    return u


async def _provider(db, kind="openrouter", base="https://openrouter.ai/api/v1") -> LlmProvider:
    p = LlmProvider(kind=kind, name=f"p-{uuid.uuid4()}", base_url=base)
    db.add(p)
    await db.flush()
    return p


async def _model(db, provider_id, identifier, **kw) -> LlmModel:
    m = LlmModel(
        provider_id=provider_id, model_identifier=identifier, display_name=identifier, **kw
    )
    db.add(m)
    await db.flush()
    return m


def _client(user) -> AsyncClient:
    app = create_app()
    actor = make_actor(user)

    async def override():
        return actor

    app.dependency_overrides[get_current_user] = override
    app.dependency_overrides[get_admin_user] = override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _ctx(db, model_id) -> int | None:
    return (
        await db.execute(
            select(LlmModel.context_window)
            .where(LlmModel.id == model_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _run_tool(name, args, actor, **kw):
    tool = get_admin_tool(name)
    before = asyncio.all_tasks()
    res = await run_admin_tool(
        tool, args, actor=actor, audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()), **kw
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return res


# --- the confirm card carries the rows -----------------------------


class _Ws:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, data):
        self.sent.append(data)


@pytest.mark.asyncio
async def test_confirm_request_frame_carries_the_per_field_rows(db, provider_http):
    provider_http.body = _list(ALPHA, {"id": "vendor/beta", "context_length": 8000})
    user = await _admin(db)
    p = await _provider(db)
    await _model(db, p.id, "vendor/alpha", context_window=100000)
    await _model(db, p.id, "vendor/gone", context_window=1000)
    ws, replies = _Ws(), PendingReplyRegistry()
    cb = agent_ws._build_confirm_cb(ws, replies, AsyncMock())

    task = asyncio.create_task(
        _run_tool(
            "refresh_models_from_provider",
            {"provider_id": str(p.id)},
            make_actor(user),
            confirm_cb=cb,
        )
    )
    for _ in range(200):
        if ws.sent:
            break
        await asyncio.sleep(0.01)
    frame = ws.sent[0]
    assert frame["type"] == "confirm_request"
    details = frame["details"]
    assert details["columns"] == ["Model", "Field", "Current", "Provider", "Source"]
    assert ["vendor/alpha", "Context window", "100000", "200000", "provider"] in details["rows"]
    assert ["vendor/alpha", "Max output tokens", "—", "64000", "provider"] in details["rows"]
    assert any("vendor/gone" in n and "not found at the provider" in n for n in details["notes"])

    replies.resolve(frame["request_id"], {"approved": True})
    result = await task
    assert result.status == "success", result.error
    assert (
        await _ctx(
            db,
            (
                await db.execute(
                    select(LlmModel.id).where(LlmModel.model_identifier == "vendor/alpha")
                )
            ).scalar_one(),
        )
        == 200000
    )


@pytest.mark.asyncio
async def test_tool_writes_only_what_was_approved_not_what_changed_since(db, provider_http):
    provider_http.body = _list(ALPHA)
    user = await _admin(db)
    p = await _provider(db)
    alpha = await _model(db, p.id, "vendor/alpha", context_window=100000)

    async def cb(tool, args):
        # The provider's number moves after the card was built, before Apply.
        provider_http.body = _list({**ALPHA, "context_length": 300000})
        return True

    result = await _run_tool(
        "refresh_models_from_provider",
        {"provider_id": str(p.id), "fields": ["context_window"]},
        make_actor(user),
        confirm_cb=cb,
    )
    assert result.status == "success", result.error
    (outcome,) = result.payload.models
    assert outcome.status == "unchanged"
    assert outcome.skipped_fields == ["context_window"]
    assert "changed since preview, not applied" in outcome.message.lower()
    assert await _ctx(db, alpha.id) == 100000


@pytest.mark.asyncio
async def test_rest_apply_rechecks_the_previewed_value(db, provider_http):
    provider_http.body = _list(ALPHA)
    user = await _admin(db)
    p = await _provider(db)
    alpha = await _model(db, p.id, "vendor/alpha", context_window=100000)
    async with _client(user) as c:
        stale = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh",
            json={
                "models": [
                    {
                        "model_id": str(alpha.id),
                        "fields": [{"field": "context_window", "value": 150000}],
                    }
                ]
            },
        )
        assert stale.status_code == 200, stale.text
        (o,) = stale.json()["models"]
        assert o["status"] == "unchanged"
        assert o["skipped_fields"] == ["context_window"]
        assert "changed since preview" in o["message"].lower()
        assert await _ctx(db, alpha.id) == 100000

        ok = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh",
            json={
                "models": [
                    {
                        "model_id": str(alpha.id),
                        "fields": [{"field": "context_window", "value": 200000}],
                    }
                ]
            },
        )
    assert ok.json()["models"][0]["status"] == "applied"
    assert await _ctx(db, alpha.id) == 200000


# --- known-table rows are opt-in ---------------------------------------------


@pytest.mark.asyncio
async def test_known_table_rows_apply_only_when_the_field_is_named(db, provider_http):
    provider_http.body = _list({"id": "gpt-4o"})
    user = await _admin(db)
    p = await _provider(db, kind="openai", base="https://api.openai.com/v1")
    m = await _model(db, p.id, "gpt-4o")
    actor = make_actor(user)

    none_named = await _run_tool(
        "refresh_models_from_provider",
        {"provider_id": str(p.id)},
        actor,
        confirm_cb=lambda t, a: _true(),
    )
    assert none_named.status == "success", none_named.error
    assert none_named.payload.models == []
    assert await _ctx(db, m.id) is None

    named = await _run_tool(
        "refresh_models_from_provider",
        {"provider_id": str(p.id), "fields": ["context_window"]},
        actor,
        confirm_cb=lambda t, a: _true(),
    )
    assert named.payload.models[0].status == "applied"
    assert await _ctx(db, m.id) == 128000


async def _true():
    return True


# --- uppercase ids ---------------------------------------------------


@pytest.mark.asyncio
async def test_uppercase_model_ids_are_accepted(db, provider_http):
    provider_http.body = _list(ALPHA)
    user = await _admin(db)
    p = await _provider(db)
    alpha = await _model(db, p.id, "vendor/alpha", context_window=100000)
    async with _client(user) as c:
        r = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh",
            json={
                "models": [
                    {
                        "model_id": str(alpha.id).upper(),
                        "fields": [{"field": "context_window", "value": 200000}],
                    }
                ]
            },
        )
        pre = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh-preview",
            json={"model_ids": [str(alpha.id).upper()]},
        )
    assert r.status_code == 200, r.text
    assert r.json()["models"][0]["status"] == "applied"
    assert pre.status_code == 200, pre.text


# --- pagination ------------------------------------------------------


def _anthropic_pages(request: httpx.Request) -> httpx.Response:
    after = request.url.params.get("after_id")
    if after is None:
        return httpx.Response(
            200,
            json={
                "data": [{"id": "claude-a", "display_name": "A", "max_input_tokens": 1000}],
                "has_more": True,
                "last_id": "claude-a",
            },
        )
    return httpx.Response(
        200,
        json={
            "data": [{"id": "claude-b", "display_name": "B", "max_input_tokens": 2000}],
            "has_more": False,
            "last_id": "claude-b",
        },
    )


@pytest.mark.asyncio
async def test_anthropic_list_is_requested_at_the_max_page_size_and_followed(provider_http):
    provider_http.handler = _anthropic_pages
    from backend.db.constants import ProviderKind

    ep = discoverer.ProviderEndpoint(ProviderKind.ANTHROPIC, "https://api.anthropic.com", None)
    result = await discoverer.fetch_models(ep, "k")
    assert [m.id for m in result.models] == ["claude-a", "claude-b"]
    assert result.truncated is False
    assert provider_http.requests[0].url.params["limit"] == "1000"
    assert provider_http.requests[1].url.params["after_id"] == "claude-a"


@pytest.mark.asyncio
async def test_gemini_list_is_requested_at_the_max_page_size_and_followed(provider_http):
    def pages(request):
        if request.url.params.get("pageToken") is None:
            return httpx.Response(
                200, json={"models": [{"name": "models/g1"}], "nextPageToken": "T2"}
            )
        return httpx.Response(200, json={"models": [{"name": "models/g2"}]})

    provider_http.handler = pages
    from backend.db.constants import ProviderKind

    ep = discoverer.ProviderEndpoint(
        ProviderKind.GOOGLE, "https://generativelanguage.googleapis.com", None
    )
    result = await discoverer.fetch_models(ep, "k")
    assert [m.id for m in result.models] == ["g1", "g2"]
    assert provider_http.requests[0].url.params["pageSize"] == "1000"
    assert provider_http.requests[1].url.params["pageToken"] == "T2"


@pytest.mark.asyncio
async def test_pages_are_bounded_and_a_truncated_list_is_flagged(provider_http):
    n = {"i": 0}

    def endless(request):
        n["i"] += 1
        return httpx.Response(
            200,
            json={
                "data": [{"id": f"claude-{n['i']}", "display_name": "x"}],
                "has_more": True,
                "last_id": f"claude-{n['i']}",
            },
        )

    provider_http.handler = endless
    from backend.constants import DISCOVERY_MAX_PAGES
    from backend.db.constants import ProviderKind

    assert DISCOVERY_MAX_PAGES == 10
    ep = discoverer.ProviderEndpoint(ProviderKind.ANTHROPIC, "https://api.anthropic.com", None)
    result = await discoverer.fetch_models(ep, "k")
    assert len(provider_http.requests) == 10
    assert len(result.models) == 10
    assert result.truncated is True


@pytest.mark.asyncio
async def test_a_truncated_list_reports_unmatched_models_as_not_checked(db, provider_http):
    n = {"i": 0}

    def endless(request):
        n["i"] += 1
        return httpx.Response(
            200,
            json={
                "data": [{"id": f"claude-{n['i']}", "display_name": "x", "max_input_tokens": 5000}],
                "has_more": True,
                "last_id": f"claude-{n['i']}",
            },
        )

    provider_http.handler = endless
    user = await _admin(db)
    p = await _provider(db, kind="anthropic", base="https://api.anthropic.com")
    await _model(db, p.id, "claude-3", context_window=1)
    await _model(db, p.id, "claude-zzz", context_window=1)
    async with _client(user) as c:
        r = await c.post(f"/api/admin/providers/{p.id}/models/refresh-preview", json={})
    by = {m["model_identifier"]: m for m in r.json()["models"]}
    assert by["claude-3"]["status"] == "changes"
    assert by["claude-zzz"]["status"] == "not_checked"
    assert "not checked" in by["claude-zzz"]["message"].lower()


# --- no session held across the network -----------------------------------


@pytest.mark.asyncio
async def test_model_limits_lookup_does_not_hold_a_session_across_the_network(
    db, provider_http, monkeypatch
):
    from backend.services import providers as providers_service

    orig = providers_service.session
    depth = {"open": 0}
    seen: list[int] = []

    @contextlib.asynccontextmanager
    async def tracked():
        depth["open"] += 1
        try:
            async with orig() as s:
                yield s
        finally:
            depth["open"] -= 1

    async def fake_fetch(endpoint, api_key):
        seen.append(depth["open"])
        from backend.llm_discovery.schemas import DiscoveryResult

        return DiscoveryResult.success([DiscoveredModel(id="vendor/alpha", context_window=5)])

    monkeypatch.setattr(providers_service, "session", tracked)
    monkeypatch.setattr(providers_service, "fetch_models", fake_fetch)
    p = await _provider(db)
    got = await providers_service.discover_one_model_limits(p.id, "vendor/alpha")
    assert got.context_window == 5
    assert seen == [0]


@pytest.mark.asyncio
async def test_discover_models_does_not_hold_a_session_across_the_fetch(
    db, provider_http, monkeypatch
):
    from backend.services import providers as providers_service

    orig = providers_service.session
    depth = {"open": 0}
    seen: list[int] = []

    @contextlib.asynccontextmanager
    async def tracked():
        depth["open"] += 1
        try:
            async with orig() as s:
                yield s
        finally:
            depth["open"] -= 1

    async def fake_fetch(endpoint, api_key):
        seen.append(depth["open"])
        from backend.llm_discovery.schemas import DiscoveryResult

        return DiscoveryResult.success(
            [DiscoveredModel(id="vendor/alpha"), DiscoveredModel(id="vendor/new")]
        )

    monkeypatch.setattr(providers_service, "session", tracked)
    monkeypatch.setattr(discoverer, "fetch_models", fake_fetch)
    p = await _provider(db)
    await _model(db, p.id, "vendor/alpha")
    result = await providers_service.discover_provider_models(p.id)
    assert seen == [0]
    assert {m.id: m.already_added for m in result.models} == {
        "vendor/alpha": True,
        "vendor/new": False,
    }
