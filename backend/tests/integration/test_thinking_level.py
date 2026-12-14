"""Integration tests for per-model thinking level (llm_models.thinking_level).

Covers:
  1. thinking_level='minimal' → resolve_model returns a Model whose settings
     carry {"thinking": "minimal"}.
  2. thinking_level='off' → settings carry {"thinking": False}.
  3. thinking_level=NULL → Model.settings is None (byte-identical to pre-feature).
  4. Admin API: PATCH with valid level → 200 + persisted; PATCH with null →
     cleared (NULL); PATCH with invalid value → 422.
  5. Cache interplay: warm cache → PATCH thinking level via endpoint → next
     resolve_model reflects the new level.

Requires a real PostgreSQL instance with pgcrypto (collhive_test database).
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.providers.registry import clear_model_cache, resolve_model
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


# ---------------------------------------------------------------------------
# Cache hygiene: clear before/after every test to prevent cross-test leakage.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_cache_around_test():
    """Clear the model cache before and after each test in this file."""
    clear_model_cache()
    yield
    clear_model_cache()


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


async def _make_provider(
    db: AsyncSession,
    *,
    name: str | None = None,
    base_url: str = "https://api.openai.com",
    enabled: bool = True,
) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible",
        name=name or f"provider-{uuid.uuid4()}",
        base_url=base_url,
        enabled=enabled,
    )
    db.add(provider)
    await db.flush()
    return provider


async def _make_credential(db: AsyncSession, provider_id: uuid.UUID, api_key: str) -> None:
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": provider_id, "api_key": api_key, "key": KEY},
    )


async def _make_model(
    db: AsyncSession,
    provider_id: uuid.UUID,
    *,
    model_identifier: str = "gpt-4o",
    enabled: bool = True,
    thinking_level: str | None = None,
) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id,
        model_identifier=model_identifier,
        display_name="Test Model",
        enabled=enabled,
        thinking_level=thinking_level,
    )
    db.add(model)
    await db.flush()
    return model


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


def _make_app(user: User, db: AsyncSession):
    """Build a FastAPI app with overridden auth + DB session for HTTP-level tests."""
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return app


# ---------------------------------------------------------------------------
# Scenario 1: thinking_level='minimal' → settings carry {"thinking": "minimal"}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_model_minimal_thinking_level(db):
    """Model with thinking_level='minimal' → resolved Model.settings == {"thinking": "minimal"}.

    pydantic-ai Model objects expose settings via the .settings attribute
    (backed by _settings in __dict__).  A plain dict is accepted by the
    constructor and returned as-is; no ModelSettings conversion needed here.
    """
    provider = await _make_provider(db, name=f"openai-{uuid.uuid4()}")
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id, thinking_level="minimal")

    result = await resolve_model(model.id, db)

    assert result.settings == {"thinking": "minimal"}


# ---------------------------------------------------------------------------
# Scenario 2: thinking_level='off' → settings carry {"thinking": False}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_model_off_thinking_level(db):
    """Model with thinking_level='off' → resolved Model.settings == {"thinking": False}."""
    provider = await _make_provider(db, name=f"openai-{uuid.uuid4()}")
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id, thinking_level="off")

    result = await resolve_model(model.id, db)

    assert result.settings == {"thinking": False}


# ---------------------------------------------------------------------------
# Scenario 3: thinking_level=NULL → Model.settings is None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_model_null_thinking_level(db):
    """Model with thinking_level=NULL → resolved Model.settings is None.

    This is byte-identical to the pre-feature behaviour: no settings kwarg
    is passed to the model constructor.
    """
    provider = await _make_provider(db, name=f"openai-{uuid.uuid4()}")
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id, thinking_level=None)

    result = await resolve_model(model.id, db)

    assert result.settings is None


# ---------------------------------------------------------------------------
# Scenario 4: Admin API PATCH semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_model_thinking_level_valid(db):
    """PATCH with a valid thinking_level returns 200 and persists the value."""
    user = await _make_admin_user(db)
    provider = await _make_provider(db, name=f"openai-{uuid.uuid4()}")
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"thinking_level": "low"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["thinking_level"] == "low"

    # Confirm DB state via ORM (model is within the same transaction).
    await db.refresh(model)
    assert model.thinking_level == "low"


@pytest.mark.asyncio
async def test_patch_model_thinking_level_null_clears(db):
    """PATCH with thinking_level=null clears the column back to NULL.

    The PATCH handler uses model_dump(exclude_unset=True), so an explicitly
    sent null is treated as "set to None" (clear), not "field absent".
    """
    user = await _make_admin_user(db)
    provider = await _make_provider(db, name=f"openai-{uuid.uuid4()}")
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id, thinking_level="high")

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"thinking_level": None},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["thinking_level"] is None

    await db.refresh(model)
    assert model.thinking_level is None


@pytest.mark.asyncio
async def test_patch_model_thinking_level_invalid_returns_422(db):
    """PATCH with an invalid thinking_level value returns 422 Unprocessable Entity."""
    user = await _make_admin_user(db)
    provider = await _make_provider(db, name=f"openai-{uuid.uuid4()}")
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"thinking_level": "max"},
        )

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Scenario 5: Cache interplay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_thinking_level_clears_cache_and_reflects_on_resolve(db):
    """After a warm cache, PATCH thinking_level → next resolve reflects the new level.

    Flow:
      1. Create model with thinking_level=None → resolve → settings is None (cache warm).
      2. PATCH thinking_level='xhigh' via admin endpoint (fires clear_model_cache()).
      3. Next resolve_model() re-reads DB → settings == {"thinking": "xhigh"}.
    """
    user = await _make_admin_user(db)
    provider = await _make_provider(db, name=f"openai-{uuid.uuid4()}")
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id, thinking_level=None)

    # Step 1: warm the cache; settings should be None initially.
    first = await resolve_model(model.id, db)
    assert first.settings is None

    # Step 2: PATCH thinking level via the admin endpoint.
    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"thinking_level": "xhigh"},
        )
    assert response.status_code == 200

    # Step 3: cache was cleared by the endpoint; resolve re-reads DB.
    second = await resolve_model(model.id, db)
    assert second.settings == {"thinking": "xhigh"}
    # The object must be a fresh instance, not the cached one.
    assert second is not first
