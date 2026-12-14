"""Refresh saved models from what their provider reports.

External seams faked: the provider's HTTP (``httpx.MockTransport`` injected
into the ``httpx.AsyncClient`` the discoverer builds) and the credential
decryption read. Everything else is real: the service, the REST routes, the
Admin Control tools, ``update_model`` and its ``audit_admin_actions`` row.
"""

import asyncio
import os
import uuid
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.llm_discovery import discoverer
from backend.main import create_app
from backend.services import _llm_discovery
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_REAL_ASYNC_CLIENT = httpx.AsyncClient

OPENROUTER_LIST = {
    "data": [
        {
            "id": "vendor/alpha",
            "context_length": 200000,
            "top_provider": {"max_completion_tokens": 64000},
            "pricing": {"prompt": "0.000003", "completion": "0.000015"},
        },
        {
            # Reports a context window only: nothing else may be cleared.
            "id": "vendor/beta",
            "context_length": 32000,
            "top_provider": {"max_completion_tokens": None},
            "pricing": {"prompt": "-1", "completion": "-1"},
        },
    ]
}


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
    """Route the discoverer's HTTP to a canned list; returns the request log."""
    state = SimpleNamespace(body=OPENROUTER_LIST, requests=[], status=200)

    def handler(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        return httpx.Response(state.status, json=state.body)

    def factory(*args, **kwargs):
        return _REAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(handler), **kwargs)

    async def fake_credential(db, provider_id):
        return SimpleNamespace(api_key="sk-test")

    monkeypatch.setattr(discoverer.httpx, "AsyncClient", factory)
    monkeypatch.setattr(_llm_discovery, "get_decrypted_credential", fake_credential)
    return state


async def _admin(db: AsyncSession, role: str = "admin") -> User:
    uid = uuid.uuid4()
    user = User(email=f"u-{uid}@test.local", display_name="U", sso_subject=f"sub-{uid}", role=role)
    db.add(user)
    await db.flush()
    return user


async def _provider(db: AsyncSession) -> LlmProvider:
    p = LlmProvider(
        kind="openrouter", name=f"or-{uuid.uuid4()}", base_url="https://openrouter.ai/api/v1"
    )
    db.add(p)
    await db.flush()
    return SimpleNamespace(id=p.id)


async def _model(db: AsyncSession, provider_id, identifier: str, **kw) -> LlmModel:
    m = LlmModel(
        provider_id=provider_id, model_identifier=identifier, display_name=identifier, **kw
    )
    db.add(m)
    await db.flush()
    return SimpleNamespace(id=m.id)


def _client(user: User, *, is_admin: bool | None = True) -> AsyncClient:
    app = create_app()
    actor = make_actor(user, is_admin=is_admin)

    async def override_user():
        return actor

    app.dependency_overrides[get_current_user] = override_user
    if is_admin is not None:
        from backend.api.admin.deps import get_admin_user

        app.dependency_overrides[get_admin_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _fresh(db: AsyncSession, model_id) -> LlmModel:
    return (
        await db.execute(
            select(LlmModel)
            .where(LlmModel.id == model_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_preview_diffs_the_provider_against_saved_and_writes_nothing(db, provider_http):
    user = await _admin(db)
    p = await _provider(db)
    alpha = await _model(db, p.id, "vendor/alpha", context_window=100000)
    beta = await _model(
        db,
        p.id,
        "vendor/beta",
        context_window=32000,
        max_output_tokens=4096,
        cost_per_1k_input_tokens=Decimal("0.5"),
    )
    gone = await _model(db, p.id, "vendor/gone", context_window=8000)

    async with _client(user) as c:
        r = await c.post(f"/api/admin/providers/{p.id}/models/refresh-preview", json={})
    assert r.status_code == 200, r.text
    by_id = {m["model_identifier"]: m for m in r.json()["models"]}

    a = by_id["vendor/alpha"]
    assert a["status"] == "changes"
    fields = {f["field"]: f for f in a["fields"]}
    assert set(fields) == {
        "context_window",
        "max_output_tokens",
        "cost_per_1k_input_tokens",
        "cost_per_1k_output_tokens",
    }
    assert fields["context_window"]["current"] == 100000
    assert fields["context_window"]["provider"] == 200000
    assert fields["context_window"]["source"] == "provider"
    assert Decimal(str(fields["cost_per_1k_input_tokens"]["provider"])) == Decimal("0.003")
    assert fields["cost_per_1k_input_tokens"]["current"] is None

    # Beta: the provider reports only the context window and it already
    # matches; the saved output cap and cost are NOT cleared (not even listed).
    assert by_id["vendor/beta"]["status"] == "up_to_date"
    assert by_id["vendor/beta"]["fields"] == []

    g = by_id["vendor/gone"]
    assert g["status"] == "not_found"
    assert "not found at the provider" in g["message"].lower()

    # One list fetch for the whole provider, nothing written.
    assert len(provider_http.requests) == 1
    assert (await _fresh(db, alpha.id)).context_window == 100000
    assert (await _fresh(db, beta.id)).max_output_tokens == 4096
    assert (await _fresh(db, gone.id)).context_window == 8000


@pytest.mark.asyncio
async def test_preview_one_model_only(db, provider_http):
    user = await _admin(db)
    p = await _provider(db)
    alpha = await _model(db, p.id, "vendor/alpha")
    await _model(db, p.id, "vendor/beta")
    async with _client(user) as c:
        r = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh-preview",
            json={"model_ids": [str(alpha.id)]},
        )
    assert [m["model_identifier"] for m in r.json()["models"]] == ["vendor/alpha"]


@pytest.mark.asyncio
async def test_apply_reports_a_model_the_provider_no_longer_lists_and_leaves_it(db, provider_http):
    user = await _admin(db)
    p = await _provider(db)
    gone = await _model(db, p.id, "vendor/gone", context_window=8000)
    async with _client(user) as c:
        r = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh",
            json={
                "models": [
                    {
                        "model_id": str(gone.id),
                        "fields": [{"field": "context_window", "value": 1}],
                    }
                ]
            },
        )
    (outcome,) = r.json()["models"]
    assert outcome["status"] == "unchanged"
    assert "not found at the provider" in outcome["message"].lower()
    assert (await _fresh(db, gone.id)).context_window == 8000


@pytest.mark.asyncio
async def test_apply_refuses_a_model_whose_new_values_break_a_model_rule(db, provider_http):
    """Provider output cap (64000) at/above a context window that is NOT
    ticked (stays 50000): the model's own rule refuses it, nothing is written
    for it, and the rest of the batch still applies."""
    user = await _admin(db)
    p = await _provider(db)
    bad = await _model(db, p.id, "vendor/alpha", context_window=50000)
    ok = await _model(db, p.id, "vendor/beta", context_window=1000)
    async with _client(user) as c:
        r = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh",
            json={
                "models": [
                    {
                        "model_id": str(bad.id),
                        "fields": [{"field": "max_output_tokens", "value": 64000}],
                    },
                    {
                        "model_id": str(ok.id),
                        "fields": [{"field": "context_window", "value": 32000}],
                    },
                ]
            },
        )
    out = {o["model_identifier"]: o for o in r.json()["models"]}
    assert out["vendor/alpha"]["status"] == "refused"
    assert "must be smaller than" in out["vendor/alpha"]["message"]
    assert out["vendor/beta"]["status"] == "applied"
    assert (await _fresh(db, bad.id)).max_output_tokens is None
    assert (await _fresh(db, ok.id)).context_window == 32000


@pytest.mark.asyncio
async def test_a_provider_list_failure_is_a_clear_error_not_a_change(db, provider_http):
    user = await _admin(db)
    p = await _provider(db)
    await _model(db, p.id, "vendor/alpha")
    provider_http.status = 401
    provider_http.body = {}
    async with _client(user) as c:
        r = await c.post(f"/api/admin/providers/{p.id}/models/refresh-preview", json={})
    assert r.status_code == 502
    assert "check credentials" in r.json()["detail"]


@pytest.mark.asyncio
async def test_unknown_model_or_provider_is_404(db, provider_http):
    user = await _admin(db)
    p = await _provider(db)
    async with _client(user) as c:
        r1 = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh-preview",
            json={"model_ids": [str(uuid.uuid4())]},
        )
        r2 = await c.post(f"/api/admin/providers/{uuid.uuid4()}/models/refresh-preview", json={})
    assert r1.status_code == 404
    assert r2.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/api/admin/providers/{p}/models/refresh-preview", {}),
        ("post", "/api/admin/providers/{p}/models/refresh", {"models": []}),
        ("post", "/api/admin/providers/{p}/model-limits", {"model_identifier": "x"}),
    ],
)
async def test_the_routes_are_admin_only(db, provider_http, method, path, body):
    user = await _admin(db, role="user")
    p = await _provider(db)
    async with _client(user, is_admin=None) as c:
        r = await getattr(c, method)(path.format(p=p.id), json=body)
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_model_limits_for_the_add_form(db, provider_http):
    user = await _admin(db)
    p = await _provider(db)
    async with _client(user) as c:
        r = await c.post(
            f"/api/admin/providers/{p.id}/model-limits", json={"model_identifier": "vendor/alpha"}
        )
        missing = await c.post(
            f"/api/admin/providers/{p.id}/model-limits", json={"model_identifier": "nope"}
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["context_window"] == 200000
    assert body["max_output_tokens"] == 64000
    assert Decimal(str(body["cost_per_1k_output_tokens"])) == Decimal("0.015")
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_ollama_refresh_calls_show_only_for_the_saved_models_and_reports_a_failure(
    db, provider_http, monkeypatch
):
    """The list names three models; only the two saved ones get an
    ``/api/show``. One answers, one fails: the failed model is reported and
    left unchanged, the other shows its diff."""
    shown: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, json={"data": [{"id": "a:1"}, {"id": "b:1"}, {"id": "unsaved:1"}]}
            )
        shown.append(request.content)
        if b"b:1" in request.content:
            return httpx.Response(500)
        return httpx.Response(
            200,
            json={"model_info": {"llama.context_length": 131072, "general.architecture": "llama"}},
        )

    monkeypatch.setattr(
        discoverer.httpx,
        "AsyncClient",
        lambda *a, **k: _REAL_ASYNC_CLIENT(*a, transport=httpx.MockTransport(handler), **k),
    )
    user = await _admin(db)
    p = LlmProvider(kind="ollama", name=f"ol-{uuid.uuid4()}", base_url="http://ollama:11434/v1")
    db.add(p)
    await db.flush()
    a = await _model(db, p.id, "a:1", context_window=4096)
    b = await _model(db, p.id, "b:1", context_window=4096)

    async with _client(user) as c:
        r = await c.post(f"/api/admin/providers/{p.id}/models/refresh-preview", json={})
    by = {m["model_identifier"]: m for m in r.json()["models"]}
    assert len(shown) == 2
    assert not any(b"unsaved" in s for s in shown)
    assert by["a:1"]["status"] == "changes"
    assert by["a:1"]["fields"][0]["provider"] == 131072
    assert by["b:1"]["status"] == "error"
    assert "HTTP 500" in by["b:1"]["message"]
    assert "unchanged" in by["b:1"]["message"]

    # And applying leaves the failed one alone.
    async with _client(user) as c:
        r = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh",
            json={
                "models": [
                    {
                        "model_id": str(a.id),
                        "fields": [{"field": "context_window", "value": 131072}],
                    },
                    {
                        "model_id": str(b.id),
                        "fields": [{"field": "context_window", "value": 131072}],
                    },
                ]
            },
        )
    out = {o["model_identifier"]: o["status"] for o in r.json()["models"]}
    assert out == {"a:1": "applied", "b:1": "unchanged"}
    assert (await _fresh(db, a.id)).context_window == 131072
    assert (await _fresh(db, b.id)).context_window == 4096


# --- Admin Control tools ----------------------------------------------------


def _confirm(decision: bool, calls: list):
    async def cb(tool, args):
        calls.append(tool.name)
        return decision

    return cb


async def _run(tool_name: str, args: dict, actor, **kw):
    tool = get_admin_tool(tool_name)
    assert tool is not None
    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool, args, actor=actor, audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()), **kw
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


@pytest.mark.asyncio
async def test_preview_tool_is_read_only_and_shows_the_diff(db, provider_http):
    user = await _admin(db)
    actor = make_actor(user)
    p = await _provider(db)
    alpha = await _model(db, p.id, "vendor/alpha", context_window=100000)
    tool = get_admin_tool("preview_model_refresh")
    assert tool.mutating is False
    assert tool.on_success_ui is None

    result = await _run("preview_model_refresh", {"provider_id": str(p.id)}, actor)
    assert result.status == "success"
    (entry,) = result.payload.models
    assert entry.status == "changes"
    assert {f.field for f in entry.fields} >= {"context_window"}
    assert (await _fresh(db, alpha.id)).context_window == 100000


# --- committed data: the audit rows are written by their own session ---------


@pytest_asyncio.fixture
async def committed():
    """Rows committed through a real session (the audit writer opens its own
    and its FK to the admin user needs a committed row)."""
    engine = create_async_engine(ASYNC_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    uid = uuid.uuid4()
    async with factory() as s:
        user = User(
            email=f"c-{uid}@test.local", display_name="C", sso_subject=f"sub-{uid}", role="admin"
        )
        provider = LlmProvider(
            kind="openrouter", name=f"or-{uid}", base_url="https://openrouter.ai/api/v1"
        )
        s.add_all([user, provider])
        await s.flush()
        alpha = LlmModel(
            provider_id=provider.id,
            model_identifier="vendor/alpha",
            display_name="Alpha",
            context_window=100000,
        )
        beta = LlmModel(
            provider_id=provider.id,
            model_identifier="vendor/beta",
            display_name="Beta",
            context_window=1000,
        )
        s.add_all([alpha, beta])
        await s.commit()
    ns = SimpleNamespace(
        user=user, provider_id=provider.id, alpha_id=alpha.id, beta_id=beta.id, factory=factory
    )
    yield ns
    await engine.dispose()


async def _model_row(c, model_id) -> LlmModel:
    async with c.factory() as s:
        return (await s.execute(select(LlmModel).where(LlmModel.id == model_id))).scalar_one()


async def _updates(c) -> list[AdminAction]:
    # The audit writer is a background task: let it finish.
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    async with c.factory() as s:
        return list(
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == c.user.id,
                        AdminAction.action_type == AdminActionType.MODEL_UPDATED.value,
                    )
                )
            ).scalars()
        )


@pytest.mark.asyncio
async def test_apply_writes_only_the_ticked_fields_with_an_audit_row(committed, provider_http):
    c = committed
    async with _client(c.user) as http:
        r = await http.post(
            f"/api/admin/providers/{c.provider_id}/models/refresh",
            json={
                "models": [
                    {
                        "model_id": str(c.alpha_id),
                        "fields": [
                            {"field": "context_window", "value": 200000},
                            {"field": "cost_per_1k_input_tokens", "value": "0.003"},
                        ],
                    }
                ]
            },
        )
    assert r.status_code == 200, r.text
    (outcome,) = r.json()["models"]
    assert outcome["status"] == "applied"
    assert set(outcome["applied_fields"]) == {"context_window", "cost_per_1k_input_tokens"}

    m = await _model_row(c, c.alpha_id)
    assert m.context_window == 200000
    assert m.cost_per_1k_input_tokens == Decimal("0.003")
    # Unticked fields are untouched.
    assert m.max_output_tokens is None
    assert m.cost_per_1k_output_tokens is None

    (row,) = await _updates(c)
    assert row.confirmed_payload["model_id"] == str(c.alpha_id)
    assert row.confirmed_payload["context_window"] == 200000
    assert "max_output_tokens" not in row.confirmed_payload


@pytest.mark.asyncio
async def test_refresh_tool_is_confirm_gated_declined_changes_nothing(committed, provider_http):
    c = committed
    tool = get_admin_tool("refresh_models_from_provider")
    assert tool.mutating is True
    calls: list = []

    result = await _run(
        "refresh_models_from_provider",
        {"provider_id": str(c.provider_id)},
        make_actor(c.user),
        confirm_cb=_confirm(False, calls),
    )
    assert result.status == "declined"
    assert calls == ["refresh_models_from_provider"]
    assert (await _model_row(c, c.alpha_id)).context_window == 100000
    assert await _updates(c) == []
    # Only the read for the card was made; nothing was written.
    assert len(provider_http.requests) == 1


@pytest.mark.asyncio
async def test_refresh_tool_applies_selected_fields_after_confirm_with_audit(
    committed, provider_http
):
    c = committed
    tool = get_admin_tool("refresh_models_from_provider")
    assert tool.on_success_ui is not None
    assert tool.on_success_ui.navigate == "/admin/providers"

    result = await _run(
        "refresh_models_from_provider",
        {
            "provider_id": str(c.provider_id),
            "model_ids": [str(c.alpha_id)],
            "fields": ["context_window"],
        },
        make_actor(c.user),
        confirm_cb=_confirm(True, []),
    )
    assert result.status == "success", result.error
    (outcome,) = result.payload.models
    assert outcome.status == "applied"
    assert outcome.applied_fields == ["context_window"]

    a = await _model_row(c, c.alpha_id)
    assert a.context_window == 200000
    assert a.max_output_tokens is None  # not selected
    assert (await _model_row(c, c.beta_id)).context_window == 1000  # not in model_ids

    (row,) = await _updates(c)
    assert row.confirmed_payload["model_id"] == str(c.alpha_id)


@pytest.mark.asyncio
async def test_refresh_tool_without_filters_refreshes_every_model_and_field(
    committed, provider_http
):
    c = committed
    result = await _run(
        "refresh_models_from_provider",
        {"provider_id": str(c.provider_id)},
        make_actor(c.user),
        confirm_cb=_confirm(True, []),
    )
    assert result.status == "success", result.error
    assert {o.status for o in result.payload.models} == {"applied"}
    assert (await _model_row(c, c.alpha_id)).max_output_tokens == 64000
    assert (await _model_row(c, c.beta_id)).context_window == 32000
    assert len(await _updates(c)) == 2


@pytest.mark.asyncio
async def test_refresh_never_fills_or_clears_the_thinking_budget(db, provider_http):
    """The budget is an admin choice no provider reports. The
    preview never lists it as a field, and an applied refresh leaves it."""
    user = await _admin(db)
    p = await _provider(db)
    m = await _model(db, p.id, "vendor/alpha", thinking_budget_tokens=2048)
    async with _client(user) as c:
        preview = await c.post(f"/api/admin/providers/{p.id}/models/refresh-preview", json={})
        applied = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh",
            json={
                "models": [
                    {
                        "model_id": str(m.id),
                        "fields": [{"field": "max_output_tokens", "value": 64000}],
                    }
                ]
            },
        )
    assert preview.status_code == 200, preview.text
    assert "thinking_budget" not in preview.text
    assert applied.json()["models"][0]["status"] == "applied"
    row = await _fresh(db, m.id)
    assert (row.max_output_tokens, row.thinking_budget_tokens) == (64000, 2048)


@pytest.mark.asyncio
async def test_a_refreshed_output_cap_at_or_below_the_stored_budget_is_refused(db, provider_http):
    user = await _admin(db)
    p = await _provider(db)
    m = await _model(db, p.id, "vendor/alpha", thinking_budget_tokens=70000)
    async with _client(user) as c:
        r = await c.post(
            f"/api/admin/providers/{p.id}/models/refresh",
            json={
                "models": [
                    {
                        "model_id": str(m.id),
                        "fields": [{"field": "max_output_tokens", "value": 64000}],
                    }
                ]
            },
        )
    (outcome,) = r.json()["models"]
    assert outcome["status"] == "refused"
    assert "thinking budget" in outcome["message"]
    assert (await _fresh(db, m.id)).max_output_tokens is None
