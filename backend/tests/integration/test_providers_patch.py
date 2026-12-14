"""Integration tests for PATCH/POST /api/admin/providers.

The admin portal edits a provider's Name / Base URL / Org ID after
creation, so the REST layer must:

  * apply a field the client SENT as ``null`` (clear ``org_id`` /
    ``model_discovery_url``) and leave an omitted field alone;
  * refuse a null/blank ``name`` with a 422 naming the field, writing
    nothing (a blank ``base_url`` takes the kind's SDK default, or is a 422
    naming the kind when it has none);
  * answer a duplicate ``name`` (``llm_providers.name`` is UNIQUE) with a 409
    and a readable message — on create AND update — not a 500, and leave the
    app able to serve the next request.

Same app/DB pattern as ``test_providers_delete.py``: a rolled-back
transaction per test, the service seam pointed at it.
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.identity import User
from backend.db.models.providers import LlmProvider
from backend.main import create_app
from backend.tests.fixtures.provider_kinds import sdk_base_url_env_cleared  # noqa: F401
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_provider(db: AsyncSession, **kwargs) -> LlmProvider:
    provider = LlmProvider(
        kind=kwargs.pop("kind", "openai_compatible"),
        name=kwargs.pop("name", f"provider-{uuid.uuid4()}"),
        base_url=kwargs.pop("base_url", "https://example.com"),
        **kwargs,
    )
    db.add(provider)
    await db.flush()
    return provider


def _client(user: User) -> AsyncClient:
    app = create_app()
    actor = make_actor(user)

    async def override_user():
        return actor

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _reload(db: AsyncSession, provider_id: uuid.UUID) -> LlmProvider:
    db.expire_all()
    return await db.get(LlmProvider, provider_id)


@pytest.mark.asyncio
async def test_patch_null_clears_org_id_and_discovery_url(db):
    user = await _make_admin_user(db)
    provider = await _make_provider(
        db, org_id="org-1", model_discovery_url="https://disc.example/models"
    )
    async with _client(user) as c:
        r = await c.patch(f"/api/admin/providers/{provider.id}", json={"org_id": None})
        assert r.status_code == 200, r.text
        assert r.json()["org_id"] is None
        # The untouched discovery URL survives a patch that didn't send it.
        assert r.json()["model_discovery_url"] == "https://disc.example/models"

        r = await c.patch(f"/api/admin/providers/{provider.id}", json={"model_discovery_url": None})
        assert r.status_code == 200, r.text
        assert r.json()["model_discovery_url"] is None

    persisted = await _reload(db, provider.id)
    assert persisted.org_id is None
    assert persisted.model_discovery_url is None


@pytest.mark.asyncio
async def test_patch_name_only_leaves_other_fields(db):
    user = await _make_admin_user(db)
    provider = await _make_provider(db, org_id="org-keep")
    new_name = f"renamed-{uuid.uuid4()}"
    async with _client(user) as c:
        r = await c.patch(f"/api/admin/providers/{provider.id}", json={"name": new_name})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == new_name
    assert body["org_id"] == "org-keep"
    assert body["base_url"] == "https://example.com"


_NO_DEFAULT = "base_url is required for kind 'openai_compatible': " + (
    "OpenAI-compatible (generic) has no default Base URL"
)


@pytest.mark.parametrize(
    ("payload", "detail"),
    [
        ({"name": None}, "name must not be blank"),
        ({"name": ""}, "name must not be blank"),
        # The test provider's kind (openai_compatible) has no SDK default.
        ({"base_url": ""}, _NO_DEFAULT),
        ({"base_url": None}, _NO_DEFAULT),
    ],
)
@pytest.mark.asyncio
async def test_patch_blank_required_field_is_422_and_writes_nothing(db, payload, detail):
    user = await _make_admin_user(db)
    provider = await _make_provider(db)
    async with _client(user) as c:
        r = await c.patch(
            f"/api/admin/providers/{provider.id}", json={**payload, "org_id": "not-written"}
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == detail

    persisted = await _reload(db, provider.id)
    assert persisted.name == provider.name
    assert persisted.base_url == "https://example.com"
    assert persisted.org_id is None


@pytest.mark.asyncio
async def test_patch_duplicate_name_is_409_and_app_keeps_working(db):
    user = await _make_admin_user(db)
    taken = await _make_provider(db)
    provider = await _make_provider(db)
    # Plain values, read up front: in this test the service shares the test's
    # session, and the rolled-back savepoint expires the ORM objects.
    taken_name, provider_id, provider_name = taken.name, provider.id, provider.name
    async with _client(user) as c:
        r = await c.patch(
            f"/api/admin/providers/{provider_id}",
            json={"name": taken_name, "org_id": "not-written"},
        )
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == f"A provider named {taken_name!r} already exists."

        # The next request on the same app (and the same DB session) works.
        r2 = await c.patch(f"/api/admin/providers/{provider_id}", json={"org_id": "after"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["org_id"] == "after"
        assert r2.json()["name"] == provider_name

    persisted = await _reload(db, provider_id)
    assert persisted.name == provider_name
    assert persisted.org_id == "after"


@pytest.mark.asyncio
async def test_create_duplicate_name_is_409_and_app_keeps_working(db):
    user = await _make_admin_user(db)
    taken = await _make_provider(db)
    taken_name, taken_id = taken.name, taken.id
    async with _client(user) as c:
        r = await c.post(
            "/api/admin/providers",
            json={
                "name": taken_name,
                "kind": "openai_compatible",
                "base_url": "https://dup.example",
                "api_key": "k",
            },
        )
        assert r.status_code == 409, r.text
        assert r.json()["detail"] == f"A provider named {taken_name!r} already exists."

        r2 = await c.get(f"/api/admin/providers/{taken_id}")
        assert r2.status_code == 200, r2.text

    count = await db.scalar(
        select(func.count()).select_from(LlmProvider).where(LlmProvider.name == taken_name)
    )
    assert count == 1


@pytest.mark.asyncio
async def test_patch_rename_keeps_the_kind(db):
    """``anthropic`` ->
    ``Anthropic (prod)`` goes through; the kind, and so the SDK, is
    unchanged."""
    user = await _make_admin_user(db)
    provider = await _make_provider(db, name=f"anthropic-{uuid.uuid4()}", kind="anthropic")
    new_name = f"Anthropic (prod) {uuid.uuid4()}"
    async with _client(user) as c:
        r = await c.patch(f"/api/admin/providers/{provider.id}", json={"name": new_name})
    assert r.status_code == 200, r.text
    assert (r.json()["name"], r.json()["kind"]) == (new_name, "anthropic")
    assert "sdk" not in r.json()


@pytest.mark.asyncio
async def test_patch_kind_changes_it_and_its_discovery_default(db):
    user = await _make_admin_user(db)
    provider = await _make_provider(db, kind="openai_compatible", base_url="https://h.example")
    async with _client(user) as c:
        r = await c.patch(f"/api/admin/providers/{provider.id}", json={"kind": "anthropic"})
        assert r.status_code == 200, r.text
        assert r.json()["kind"] == "anthropic"
        assert r.json()["discovery_url_default"] == "https://h.example/v1/models"

        bad = await c.patch(f"/api/admin/providers/{provider.id}", json={"kind": "azure"})
        assert bad.status_code == 422, bad.text
        null = await c.patch(f"/api/admin/providers/{provider.id}", json={"kind": None})
        assert null.status_code == 422, null.text
        assert null.json()["detail"] == "kind must not be null"
    await db.refresh(provider)
    assert provider.kind == "anthropic"


@pytest.mark.asyncio
async def test_create_without_kind_is_422(db):
    """``kind`` is required on create — no default, no guess
    from the name."""
    user = await _make_admin_user(db)
    name = f"anthropic-nokind-{uuid.uuid4()}"
    async with _client(user) as c:
        r = await c.post(
            "/api/admin/providers",
            json={"name": name, "base_url": "https://x.example", "api_key": "k"},
        )
    assert r.status_code == 422, r.text
    assert any(err["loc"] == ["body", "kind"] for err in r.json()["detail"]), r.text
    count = await db.scalar(
        select(func.count()).select_from(LlmProvider).where(LlmProvider.name == name)
    )
    assert count == 0


@pytest.mark.parametrize("body_base_url", [{}, {"base_url": ""}, {"base_url": "  "}])
@pytest.mark.asyncio
async def test_create_ollama_without_base_url_is_422(db, body_base_url):
    user = await _make_admin_user(db)
    name = f"svc-ollama-{uuid.uuid4()}"
    async with _client(user) as c:
        r = await c.post(
            "/api/admin/providers",
            json={"name": name, "kind": "ollama", "api_key": "k", **body_base_url},
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == (
        "base_url is required for kind 'ollama': Ollama has no default Base URL"
    )
    count = await db.scalar(
        select(func.count()).select_from(LlmProvider).where(LlmProvider.name == name)
    )
    assert count == 0


@pytest.mark.asyncio
async def test_create_stores_the_kind_regardless_of_the_name(db):
    """ "Anthropic (prod)" with kind anthropic is an Anthropic provider; a
    provider named "anthropic" with kind groq is a Groq one."""
    user = await _make_admin_user(db)
    async with _client(user) as c:
        a = await c.post(
            "/api/admin/providers",
            json={
                "name": f"Anthropic (prod) {uuid.uuid4()}",
                "kind": "anthropic",
                "base_url": "https://api.anthropic.com",
                "api_key": "k",
            },
        )
        assert a.status_code == 201, a.text
        assert a.json()["kind"] == "anthropic"
        assert a.json()["discovery_url_default"] == "https://api.anthropic.com/v1/models"
        listed = await c.get("/api/admin/providers")
    by_id = {p["id"]: p for p in listed.json()}
    assert by_id[a.json()["id"]]["kind"] == "anthropic"


@pytest.mark.usefixtures("sdk_base_url_env_cleared")
@pytest.mark.asyncio
async def test_list_provider_kinds(db):
    """``GET /api/admin/providers/kinds`` — every kind, in ``ProviderKind``
    order, with the SDK default Base URL and the field rules."""
    from backend.db.constants import ProviderKind
    from backend.providers.registry import default_base_url

    user = await _make_admin_user(db)
    async with _client(user) as c:
        r = await c.get("/api/admin/providers/kinds")
    assert r.status_code == 200, r.text
    kinds = r.json()
    assert [k["kind"] for k in kinds] == [k.value for k in ProviderKind]
    assert len(kinds) == 26
    by_kind = {k["kind"]: k for k in kinds}

    required = {"openai_compatible", "ollama", "vllm", "litellm", "huggingface"}
    assert {k for k, v in by_kind.items() if v["base_url_required"]} == required
    for kind, info in by_kind.items():
        assert info["default_base_url"] == default_base_url(ProviderKind(kind))
        assert (info["default_base_url"] is None) == (kind in required), kind
        assert info["base_url_help"], kind
        assert info["label"], kind
        assert info["discovery_available"] == (info["discovery_path"] is not None), kind
    assert {k for k, v in by_kind.items() if v["org_id_applies"]} == {"openai"}
    assert {k for k, v in by_kind.items() if not v["discovery_available"]} == {"huggingface"}
    assert by_kind["anthropic"] == {
        "kind": "anthropic",
        "label": "Anthropic",
        "default_base_url": "https://api.anthropic.com",
        "base_url_required": False,
        "base_url_help": by_kind["anthropic"]["base_url_help"],
        "org_id_applies": False,
        "discovery_available": True,
        "discovery_path": "/v1/models",
        "thinking_budget": "per_model",
        "thinking_budget_unsupported_reason": None,
    }
    assert by_kind["google"]["discovery_path"] == "/v1beta/models"
    assert by_kind["groq"]["discovery_path"] == "/openai/v1/models"
    assert by_kind["openai"]["default_base_url"] == "https://api.openai.com/v1"
    assert by_kind["openai"]["discovery_path"] == "/models"


@pytest.mark.asyncio
async def test_create_blank_name_is_422(db):
    user = await _make_admin_user(db)
    async with _client(user) as c:
        r = await c.post(
            "/api/admin/providers",
            json={
                "name": "  ",
                "kind": "openai_compatible",
                "base_url": "https://x.example",
                "api_key": "k",
            },
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == "name must not be blank"
