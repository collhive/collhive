"""Integration coverage for ``resolve_model``'s multi-provider query shape.

Closes a test gap:
the unit tests for the extracted ``_provider_registry.py`` query helper mock
``db.execute`` and never inspect the built ``select()``, so they can't catch
a broken JOIN or a dropped decrypt call. Two mutation probes proved this:

  * Mutation A — patching ``decrypt_column`` to the identity function (so
    ``resolve_model`` hands pgcrypto ciphertext to the provider constructor
    as its API key) — the whole existing suite stayed green.
  * Mutation B — dropping the ``LlmProviderCredential`` join in
    ``get_model_provider_credential_row`` (leaving an implicit cartesian
    product) — also stayed green, because every existing fixture creates
    exactly one provider with one credential, so the cross join still
    yields exactly one row.

Mutation B is a real production risk: with two enabled providers that each
have a credential (the normal deployment shape — e.g. Anthropic for the
supervisor, Gemini for the answering model), the cartesian product returns
2 rows and ``.one_or_none()`` raises ``MultipleResultsFound`` on every chat
turn (``resolve_model`` sits on that critical path).

This test seeds two enabled providers, each with its own genuinely
``pgp_sym_encrypt``'d credential, and asserts the model resolved for one of
them carries *that* provider's plaintext key — never the other provider's,
and never ciphertext. It fails under both mutations above.
"""

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.providers import LlmModel, LlmProvider
from backend.providers.registry import resolve_model
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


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
# Helpers (mirror backend/tests/integration/test_provider_registry.py)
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
    """Insert a REAL pgp_sym_encrypt'd credential row — never a fake/plaintext stand-in."""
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


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_model_with_two_enabled_providers_returns_correct_plaintext_key(db):
    """Two enabled providers, each with its own encrypted credential.

    This is the normal deployment shape (e.g. an Anthropic provider for the
    supervisor and a Gemini provider for the answering model) and is the
    exact scenario that breaks if the model+provider+credential query's
    JOIN degenerates into a cartesian product: with N providers x 1
    credential each, a missing/wrong join returns N rows for a query that
    must return exactly one, and ``.one_or_none()`` raises
    ``MultipleResultsFound``.
    """
    provider_a = await _make_provider(
        db, name=f"anthropic-{uuid.uuid4()}", base_url="https://api.anthropic.com"
    )
    await _make_credential(db, provider_a.id, "sk-ant-provider-a-secret")
    model_a = await _make_model(db, provider_a.id, model_identifier="claude-opus-4-7")

    provider_b = await _make_provider(
        db, name=f"google-{uuid.uuid4()}", base_url="https://generativelanguage.googleapis.com"
    )
    await _make_credential(db, provider_b.id, "sk-google-provider-b-secret")
    await _make_model(db, provider_b.id, model_identifier="gemini-3-pro")

    resolved = await resolve_model(model_a.id, db)

    # Must be the correct provider's PLAINTEXT key — not the other
    # provider's key (cartesian-product / wrong-join symptom) and not
    # pgcrypto ciphertext (missing-decrypt symptom).
    assert resolved.client.api_key == "sk-ant-provider-a-secret"
    assert resolved.client.api_key != "sk-google-provider-b-secret"
