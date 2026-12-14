"""Integration tests for the LLM provider registry.

Requires a real PostgreSQL instance with pgcrypto (collhive_test database).
"""

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.activity.tracked_model import TrackedModel
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.providers import LlmModel, LlmProvider
from backend.providers.registry import (
    ModelNotFoundError,
    ModelUnavailableError,
    is_model_available,
    resolve_model,
)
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
# Helpers
# ---------------------------------------------------------------------------


async def _make_provider(
    db: AsyncSession,
    *,
    name: str | None = None,
    kind: str = "openai_compatible",
    base_url: str = "https://api.openai.com",
    enabled: bool = True,
) -> LlmProvider:
    provider = LlmProvider(
        kind=kind,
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


# ---------------------------------------------------------------------------
# Tests: is_model_available
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_model_available_both_enabled(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)

    assert await is_model_available(model.id, db) is True


@pytest.mark.asyncio
async def test_is_model_available_model_disabled(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id, enabled=False)

    assert await is_model_available(model.id, db) is False


@pytest.mark.asyncio
async def test_is_model_available_provider_disabled(db):
    provider = await _make_provider(db, enabled=False)
    model = await _make_model(db, provider.id)

    assert await is_model_available(model.id, db) is False


@pytest.mark.asyncio
async def test_is_model_available_unknown_id(db):
    assert await is_model_available(uuid.uuid4(), db) is False


# ---------------------------------------------------------------------------
# Tests: resolve_model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_model_openai(db):
    provider = await _make_provider(db, name="openai", base_url="https://api.openai.com")
    await _make_credential(db, provider.id, "sk-test-key")
    model = await _make_model(db, provider.id, model_identifier="gpt-4o")

    result = await resolve_model(model.id, db)

    from pydantic_ai.models.openai import OpenAIChatModel

    # Every resolved model is wrapped in a call-counting TrackedModel.
    assert isinstance(result, TrackedModel)
    assert isinstance(result.wrapped, OpenAIChatModel)


@pytest.mark.asyncio
async def test_resolve_model_anthropic_by_kind_whatever_the_name(db):
    """The stored kind picks the SDK — "Anthropic (prod)" (which
    an earlier name rule built as OpenAI-compatible) is an Anthropic provider."""
    provider = await _make_provider(
        db,
        name=f"Anthropic (prod) {uuid.uuid4()}",
        kind="anthropic",
        base_url="https://api.anthropic.com",
    )
    await _make_credential(db, provider.id, "sk-ant-test-key")
    model = await _make_model(db, provider.id, model_identifier="claude-opus-4-7")

    result = await resolve_model(model.id, db)

    from pydantic_ai.models.anthropic import AnthropicModel

    assert type(result.wrapped) is AnthropicModel


@pytest.mark.asyncio
async def test_resolve_model_name_anthropic_with_another_kind_is_not_anthropic(db):
    """The converse: a provider NAMED "anthropic" whose kind is groq builds
    a Groq model."""
    from pydantic_ai.models.groq import GroqModel

    provider = await _make_provider(db, name="anthropic", kind="groq", base_url="https://g.example")
    await _make_credential(db, provider.id, "gsk-test-key")
    model = await _make_model(db, provider.id, model_identifier="llama-3.3-70b-versatile")

    result = await resolve_model(model.id, db)

    assert type(result.wrapped) is GroqModel


@pytest.mark.asyncio
async def test_resolve_model_not_found(db):
    with pytest.raises(ModelNotFoundError):
        await resolve_model(uuid.uuid4(), db)


@pytest.mark.asyncio
async def test_resolve_model_disabled_raises(db):
    provider = await _make_provider(db)
    await _make_credential(db, provider.id, "sk-test")
    model = await _make_model(db, provider.id, enabled=False)

    with pytest.raises(ModelUnavailableError):
        await resolve_model(model.id, db)


@pytest.mark.asyncio
async def test_resolve_model_provider_disabled_raises(db):
    provider = await _make_provider(db, enabled=False)
    await _make_credential(db, provider.id, "sk-test")
    model = await _make_model(db, provider.id)

    with pytest.raises(ModelUnavailableError):
        await resolve_model(model.id, db)


# ---------------------------------------------------------------------------
# Tests: a model the kind's SDK refuses to BUILD
# ---------------------------------------------------------------------------


async def _openrouter_model(db: AsyncSession, model_identifier: str) -> LlmModel:
    provider = await _make_provider(
        db, kind="openrouter", base_url="https://openrouter.example/api/v1"
    )
    await _make_credential(db, provider.id, "sk-or-test")
    return await _make_model(db, provider.id, model_identifier=model_identifier)


@pytest.mark.asyncio
async def test_resolve_model_wraps_a_build_error_as_unavailable(db):
    """OpenRouter refuses an id without its upstream prefix at construction
    (a pydantic-ai ``UserError``); resolve_model reports it as
    ``ModelUnavailableError`` carrying the SDK's message, not a bare
    ``UserError``."""
    from pydantic_ai.exceptions import UserError

    model = await _openrouter_model(db, "gpt-4o")

    with pytest.raises(ModelUnavailableError) as exc_info:
        await resolve_model(model.id, db)
    assert "could not be built" in str(exc_info.value)
    assert "OpenRouter model names must be prefixed" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, UserError)

    prefixed = await _openrouter_model(db, "openai/gpt-4o")
    assert type((await resolve_model(prefixed.id, db)).wrapped).__name__ == "OpenRouterModel"


@pytest.mark.asyncio
async def test_an_unbuildable_backup_is_skipped_and_the_run_keeps_its_primary(db, caplog):
    """The turn's model resolution (``resolve_persona_skill_models``, the
    subagent's — the Supervisor's backup handling catches the same two
    errors): an unbuildable backup is marked skipped with a warning and
    the run proceeds on the primary, instead of the SDK error aborting it."""
    from types import SimpleNamespace

    from backend.agents.groups.base import resolve_persona_skill_models
    from backend.tests.fixtures.persona_access import make_persona

    primary_provider = await _make_provider(db, base_url="https://primary.example/v1")
    await _make_credential(db, primary_provider.id, "sk-primary")
    primary = await _make_model(db, primary_provider.id, model_identifier="gpt-4o")
    backup = await _openrouter_model(db, "gpt-4o")  # unprefixed: cannot be built
    # A one-entry backup list holding the unbuildable model.
    persona = await make_persona(db, name="P", model_id=primary.id, backup_model_id=backup.id)
    skill = SimpleNamespace(id=uuid.uuid4(), name="s")

    with caplog.at_level("WARNING", logger="backend.agents.backups"):
        model, backups, primary_id = await resolve_persona_skill_models(db, persona, skill)

    assert primary_id == primary.id
    assert model.model_name == "gpt-4o"
    # Kept in the list, marked skipped — the fallback
    # walk traces it and moves on.
    assert [(b.model, b.skip_reason) for b in backups] == [(None, "unavailable")]
    assert "cannot be built — it will be skipped: " in caplog.text
    # The log line carries the cause.
    assert "OpenRouter model names must be prefixed" in caplog.text


@pytest.mark.asyncio
async def test_a_non_sdk_build_error_propagates_as_itself(db):
    """Only the SDK's ``UserError`` is reported as model-unavailable; a
    programming error while building (here a ``TypeError``) is not hidden
    behind a quiet "backup unavailable" — it propagates."""
    from unittest.mock import patch

    provider = await _make_provider(db, base_url="https://p.example/v1")
    await _make_credential(db, provider.id, "sk-x")
    model = await _make_model(db, provider.id, model_identifier="gpt-4o")

    with patch("backend.providers.registry._build_model", side_effect=TypeError("bad kind spec")):
        with pytest.raises(TypeError, match="bad kind spec"):
            await resolve_model(model.id, db)
