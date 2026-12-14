"""Tests for the shared credential-crypto helpers.

These are round-trip tests against real pgcrypto, not mocks: the whole point of
the module is the exact SQL it emits, so a test that stubbed the database would
verify nothing that matters.

⚠️ The NULL cases are the ones to keep. Several encrypted columns are nullable
(`refresh_token`, `oauth_client_secret`, `static_api_key`), and passing NULL to
`pgp_sym_decrypt` raises rather than returning NULL — so a regression there
surfaces as a 500 on some rarely-exercised path, not here.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import ENV_PGCRYPTO_KEY
from backend.db.models.credentials import LlmProviderCredential
from backend.services.credential_crypto import (
    credential_key,
    decrypt_column,
    decrypt_value,
    encrypt_column,
    encrypt_value,
)
from backend.tests.integration.conftest import ASYNC_URL, _current_test_session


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
# The key itself
# ---------------------------------------------------------------------------


def test_key_is_read_at_call_time_not_cached(monkeypatch):
    """An operator changing PGCRYPTO_KEY must not need a code reload.

    A cached key would make a dual-key read
    impossible to introduce without a restart.
    """
    monkeypatch.setenv(ENV_PGCRYPTO_KEY, "key-one")
    assert credential_key() == "key-one"
    monkeypatch.setenv(ENV_PGCRYPTO_KEY, "key-two")
    assert credential_key() == "key-two"


def test_key_falls_back_to_the_dev_default_when_unset(monkeypatch):
    from backend.constants import DEFAULT_PGCRYPTO_KEY

    monkeypatch.delenv(ENV_PGCRYPTO_KEY, raising=False)
    assert credential_key() == DEFAULT_PGCRYPTO_KEY


# ---------------------------------------------------------------------------
# Value round trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_encrypt_then_decrypt_returns_the_original(db):
    ciphertext = await encrypt_value(db, "sk-round-trip")
    assert ciphertext is not None
    assert bytes(ciphertext) != b"sk-round-trip", "must not be stored in the clear"
    assert await decrypt_value(db, ciphertext) == "sk-round-trip"


@pytest.mark.asyncio
async def test_encrypt_value_passes_none_through(db):
    """NULL in, NULL out. pgp_sym_encrypt(NULL) would yield NULL anyway, but
    the guard keeps callers from having to know that."""
    assert await encrypt_value(db, None) is None


@pytest.mark.asyncio
async def test_decrypt_value_passes_none_through(db):
    """The important one: pgp_sym_decrypt(NULL, key) RAISES.

    Without this guard every caller reading a nullable encrypted column would
    need its own NULL check, and the ones that forgot would 500 only when a
    row happened to have no secret set.
    """
    assert await decrypt_value(db, None) is None


@pytest.mark.asyncio
async def test_decrypt_with_the_wrong_key_raises(db, monkeypatch):
    """Wrong key is a loud error, not silent garbage.

    This is what makes the outage detectable at all, and what a dual-key
    fallback will have to catch.
    """
    monkeypatch.setenv(ENV_PGCRYPTO_KEY, "key-used-to-encrypt")
    ciphertext = await encrypt_value(db, "secret")

    monkeypatch.setenv(ENV_PGCRYPTO_KEY, "a-different-key")
    with pytest.raises(Exception) as exc:
        await decrypt_value(db, ciphertext)
    assert "Wrong key" in str(exc.value) or "corrupt data" in str(exc.value).lower()


@pytest.mark.asyncio
async def test_round_trip_survives_non_ascii_and_long_values(db):
    """Provider keys and webhook secrets are arbitrary text."""
    payload = "sk-" + ("ß✓🔐" * 50)
    assert await decrypt_value(db, await encrypt_value(db, payload)) == payload


# ---------------------------------------------------------------------------
# Column expressions — used inside larger selects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_column_expressions_round_trip_through_a_real_table(db):
    """encrypt_column / decrypt_column must compose inside ordinary SQL, which
    is how every real caller uses them."""
    provider_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO llm_providers (id, name, kind, base_url, enabled)"
            " VALUES (:id, :n, 'openai_compatible', 'https://api.example.test', true)"
        ),
        {"id": provider_id, "n": f"prov-{provider_id}"},
    )
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:pid, pgp_sym_encrypt(:k, :dek))"
        ),
        {"pid": provider_id, "k": "sk-in-column", "dek": credential_key()},
    )

    got = (
        await db.execute(
            select(decrypt_column(LlmProviderCredential.api_key).label("api_key")).where(
                LlmProviderCredential.provider_id == provider_id
            )
        )
    ).scalar_one()
    assert got == "sk-in-column"


@pytest.mark.asyncio
async def test_encrypt_column_output_is_readable_by_decrypt_value(db):
    """The two forms must agree — a caller may encrypt via SQL and decrypt in
    Python, or vice versa. A key or cipher mismatch between them would only
    show up across that boundary."""
    ciphertext = (await db.execute(select(encrypt_column("cross-form")))).scalar_one()
    assert await decrypt_value(db, ciphertext) == "cross-form"


@pytest.mark.asyncio
async def test_helpers_agree_with_hand_written_pgcrypto_sql(db):
    """Cross-check against the inline SQL the 11 migrated call sites used to
    write by hand — so this refactor provably preserves their behaviour."""
    hand_written = (
        await db.execute(
            text("SELECT pgp_sym_encrypt(:p, :k)"),
            {"p": "same-both-ways", "k": credential_key()},
        )
    ).scalar_one()

    assert await decrypt_value(db, hand_written) == "same-both-ways"

    via_helper = await encrypt_value(db, "same-both-ways")
    legacy_read = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(:c, :k)"),
            {"c": via_helper, "k": credential_key()},
        )
    ).scalar_one()
    assert legacy_read == "same-both-ways"


# ---------------------------------------------------------------------------
# The production startup guard
# ---------------------------------------------------------------------------


def test_production_boot_is_refused_with_the_dev_default_key(monkeypatch):
    """PGCRYPTO_KEY had no startup guard while its two siblings did.

    Without it, a production deployment that omits the variable boots happily
    and encrypts every OAuth token, provider API key and MCP server secret
    under the public literal in this repository. docker-compose.prod.yml fails
    loudly via ${PGCRYPTO_KEY:?...}, but a bare-metal, systemd or k8s
    deployment does not — and ARCHITECTURE.md claimed the guard existed.
    """
    from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_ENVIRONMENT
    from backend.main import _check_pgcrypto_key

    monkeypatch.setenv(ENV_ENVIRONMENT, "production")
    monkeypatch.setenv(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)
    with pytest.raises(RuntimeError, match="insecure dev default"):
        _check_pgcrypto_key()


def test_production_boot_is_allowed_with_a_real_key(monkeypatch):
    from backend.constants import ENV_ENVIRONMENT
    from backend.main import _check_pgcrypto_key

    monkeypatch.setenv(ENV_ENVIRONMENT, "production")
    monkeypatch.setenv(ENV_PGCRYPTO_KEY, "a-real-32-plus-byte-production-key-value")
    _check_pgcrypto_key()  # must not raise


def test_dev_boot_is_allowed_with_the_dev_default(monkeypatch):
    """The guard is production-only — local development must keep working with
    no env var set at all."""
    from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_ENVIRONMENT
    from backend.main import _check_pgcrypto_key

    monkeypatch.setenv(ENV_ENVIRONMENT, "development")
    monkeypatch.setenv(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)
    _check_pgcrypto_key()  # must not raise
