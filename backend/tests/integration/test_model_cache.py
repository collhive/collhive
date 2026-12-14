"""Integration tests for the resolve_model in-process cache.

Covers:
  1. Cache hit — same Model object identity on second call; direct-DB mutation
     between the two calls is invisible (served from cache).
  2. clear_model_cache() — after disabling in DB + clearing cache, resolve raises.
  3. TTL expiry — monkeypatching time.monotonic past MODEL_CACHE_TTL_SECONDS causes
     re-read from DB, exposing the direct-DB mutation.
  4. Errors are not cached — a failed resolve does not poison the cache slot; after
     enabling the model in DB (no cache clear needed), resolve succeeds.
  5. Admin endpoint invalidation — disabling a model via the HTTP API after a warm
     resolve causes the next resolve_model() call to raise ModelUnavailableError,
     proving clear_model_cache() fires inside the endpoint.
  6. Hygiene autouse fixture — calls clear_model_cache() before and after each test
     so no cross-test state leaks into other modules in the same process.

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
from backend.constants import DEFAULT_PGCRYPTO_KEY, MODEL_CACHE_TTL_SECONDS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.providers import registry as registry_module
from backend.providers.registry import (
    ModelUnavailableError,
    clear_model_cache,
    resolve_model,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


# ---------------------------------------------------------------------------
# Cache hygiene: clear before/after every test so no state bleeds between tests
# or into other test modules sharing this process.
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
# Helpers — reuse naming style from test_provider_registry.py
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
) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id,
        model_identifier=model_identifier,
        display_name="Test Model",
        enabled=enabled,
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
# Scenario 1: Cache hit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cache_hit_returns_same_object_identity(db):
    """Calling resolve_model twice returns the exact same Model object (cache hit).

    After the first call, the model row is disabled directly in the DB (bypassing
    the endpoint — no clear_model_cache() is called). The second resolve still
    succeeds and returns the identical object, proving DB is not re-read.
    """
    provider = await _make_provider(db)
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id)

    first = await resolve_model(model.id, db)

    # Directly disable the model in the DB without clearing cache.
    await db.execute(
        text("UPDATE llm_models SET enabled = false WHERE id = :id"),
        {"id": str(model.id)},
    )
    await db.flush()

    second = await resolve_model(model.id, db)

    # Must be the exact same Python object — not just equal, but identical.
    assert first is second


# ---------------------------------------------------------------------------
# Scenario 2: clear_model_cache() exposes the direct-DB mutation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clear_cache_exposes_db_mutation(db):
    """After disabling in DB + calling clear_model_cache(), resolve raises."""
    provider = await _make_provider(db)
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id)

    # Warm the cache.
    await resolve_model(model.id, db)

    # Mutate directly in DB — no endpoint, so no automatic cache clear.
    await db.execute(
        text("UPDATE llm_models SET enabled = false WHERE id = :id"),
        {"id": str(model.id)},
    )
    await db.flush()

    # Manually clear the cache (simulates what an endpoint would do).
    clear_model_cache()

    with pytest.raises(ModelUnavailableError):
        await resolve_model(model.id, db)


# ---------------------------------------------------------------------------
# Scenario 3: TTL expiry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ttl_expiry_re_reads_db(db, monkeypatch):
    """A monkeypatched monotonic clock past the TTL forces a fresh DB read."""
    provider = await _make_provider(db)
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id)

    # Record the "real" time to anchor the fake clock.
    import time

    base_time = time.monotonic()

    # Warm the cache using the real clock.
    await resolve_model(model.id, db)

    # Directly disable in DB — no cache clear.
    await db.execute(
        text("UPDATE llm_models SET enabled = false WHERE id = :id"),
        {"id": str(model.id)},
    )
    await db.flush()

    # Advance the fake clock past the TTL so the cached entry is stale.
    def fake_monotonic():
        return base_time + MODEL_CACHE_TTL_SECONDS + 1

    monkeypatch.setattr(registry_module.time, "monotonic", fake_monotonic)

    # Second resolve must hit the DB again and see the disabled model.
    with pytest.raises(ModelUnavailableError):
        await resolve_model(model.id, db)


# ---------------------------------------------------------------------------
# Scenario 4: Errors are not cached
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_error_resolve_is_not_cached(db):
    """A failed resolve (disabled model) does not cache the error.

    After enabling the model directly in the DB (no cache clear needed because
    the error was never stored), resolve should succeed.
    """
    provider = await _make_provider(db)
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id, enabled=False)

    # First call — model is disabled → should raise; nothing written to cache.
    with pytest.raises(ModelUnavailableError):
        await resolve_model(model.id, db)

    # Enable in DB without clearing cache — if error was cached this would
    # still raise; if errors are not cached it will succeed.
    await db.execute(
        text("UPDATE llm_models SET enabled = true WHERE id = :id"),
        {"id": str(model.id)},
    )
    await db.flush()

    # No clear_model_cache() call — the cache must simply have no entry for this id.
    result = await resolve_model(model.id, db)

    assert result is not None


# ---------------------------------------------------------------------------
# Scenario 5: Admin endpoint invalidation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disable_model_endpoint_clears_cache(db):
    """POST .../models/{id}/disable fires clear_model_cache(); resolve raises afterward.

    Flow:
      1. Create provider + credential + model (enabled).
      2. Warm the in-process cache via resolve_model().
      3. Call the admin disable endpoint — this commits, calls clear_model_cache(),
         and the model is now disabled in the DB.
      4. A subsequent resolve_model() re-reads the DB and raises ModelUnavailableError.
    """
    user = await _make_admin_user(db)
    provider = await _make_provider(db)
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id)

    # Step 2: warm the cache.
    first = await resolve_model(model.id, db)
    assert first is not None

    # Step 3: disable via the HTTP admin endpoint.
    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/admin/providers/{provider.id}/models/{model.id}/disable"
        )
    assert response.status_code == 200

    # Step 4: cache was cleared by the endpoint; resolve must re-read the DB.
    with pytest.raises(ModelUnavailableError):
        await resolve_model(model.id, db)


# ---------------------------------------------------------------------------
# The built model carries its row's retry settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolved_model_carries_its_rows_retry_settings(db: AsyncSession):
    """``resolve_model`` reads the six retry columns into the model's
    policy — what the engine reads for THAT model, primary or backup."""
    from backend.db.constants import RetryWaitStrategy
    from backend.providers.retry_policy import RetrySettings, retry_policy_of

    provider = await _make_provider(db)
    await _make_credential(db, provider.id, "sk-x")
    model = await _make_model(db, provider.id)
    model.max_retries = 7
    model.honor_retry_after = False
    model.retry_after_max_seconds = 900
    model.retry_wait_strategy = RetryWaitStrategy.FIXED.value
    model.retry_fixed_wait_seconds = 11
    model.output_retries = 4
    default_row = await _make_model(db, provider.id, model_identifier="gpt-4o-mini")
    await db.flush()

    built = await resolve_model(model.id, db)
    assert retry_policy_of(built).settings == RetrySettings(
        max_retries=7,
        honor_retry_after=False,
        retry_after_max_seconds=900,
        wait_strategy=RetryWaitStrategy.FIXED,
        fixed_wait_seconds=11,
        output_retries=4,
    )
    # A row left at the column defaults resolves to the defaults.
    assert retry_policy_of(await resolve_model(default_row.id, db)).settings == RetrySettings()
