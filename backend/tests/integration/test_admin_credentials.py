"""Integration tests for POST /api/admin/credentials/{rekey,rotate-oauth}.

These two endpoints had **zero** test coverage before this file: neither was
reached by any route test, and ``PGCRYPTO_KEY_NEW`` appeared nowhere in the
suite. That matters more than a normal coverage gap — ``rekey`` is the *only*
recovery path for ``PGCRYPTO_KEY``. ``MESSAGE_ENCRYPTION_KEY`` has no equivalent
at all, so this is the sole re-encryption flow in the product, and the kind of
code an operator runs exactly once, mid-incident, having already changed their
environment.

⚠️ These tests encode a hazard as much as a contract — see
``test_rekey_leaves_the_running_backend_unable_to_decrypt``.
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_PGCRYPTO_KEY
from backend.db.constants import AdminActionType
from backend.db.models.identity import User
from backend.main import create_app
from backend.tests.integration.conftest import ASYNC_URL, _current_test_session, make_actor

OLD_KEY = os.environ.get(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)
NEW_KEY = "rekey-target-key-for-tests"


@pytest_asyncio.fixture
async def session_factory():
    """Fresh-engine sessionmaker for COMMITTED reads/writes.

    Needed by the audit assertions: `write_admin_action` runs on its own
    session (conftest patches the writer to a fresh-engine factory), so it
    cannot see an admin that has only been flushed into the rolled-back test
    transaction — the insert would violate the FK to `users`.
    """
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _make_committed_admin(session_factory) -> User:
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-admin-{uid}@test.local",
            display_name="Committed Rekey Admin",
            sso_subject=f"sub-committed-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


@pytest_asyncio.fixture
async def db():
    """Rolled-back transactional session, published so app code joins it.

    Same shape as every other integration file here — the `db` fixture is
    per-file in this suite, not in conftest.
    """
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
# fixtures / helpers
# ---------------------------------------------------------------------------


async def _make_admin(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Rekey Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


def _make_app(user: User):
    app = create_app()

    async def _override():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


async def _seed_provider_credential(db: AsyncSession, secret: str) -> uuid.UUID:
    provider_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO llm_providers (id, name, kind, base_url, enabled)"
            " VALUES (:id, :name, 'openai_compatible', 'https://api.example.test', true)"
        ),
        {"id": provider_id, "name": f"prov-{provider_id}"},
    )
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:pid, pgp_sym_encrypt(:secret, :key))"
        ),
        {"pid": provider_id, "secret": secret, "key": OLD_KEY},
    )
    return provider_id


async def _seed_oauth_token(
    db: AsyncSession, user_id: uuid.UUID, *, access: str, refresh: str | None
) -> uuid.UUID:
    server_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO mcp_servers (id, display_name, kind, base_url, enabled)"
            " VALUES (:id, :dn, 'native_mcp', 'https://example.test', true)"
        ),
        {"id": server_id, "dn": f"Srv {server_id}"},
    )
    await db.execute(
        text(
            "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token, refresh_token)"
            " VALUES (:uid, :sid, pgp_sym_encrypt(:acc, :key),"
            "   CASE WHEN CAST(:ref AS text) IS NULL THEN NULL"
            "        ELSE pgp_sym_encrypt(:ref, :key) END)"
        ),
        {"uid": user_id, "sid": server_id, "acc": access, "ref": refresh, "key": OLD_KEY},
    )
    return server_id


async def _decrypt(db: AsyncSession, sql: str, params: dict) -> str | None:
    return (await db.execute(text(sql), params)).scalar_one()


# ---------------------------------------------------------------------------
# rekey — guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rekey_without_new_key_env_returns_400_and_changes_nothing(db, monkeypatch):
    """No PGCRYPTO_KEY_NEW → refuse. The data must be untouched, not half-rekeyed."""
    monkeypatch.delenv("PGCRYPTO_KEY_NEW", raising=False)
    admin = await _make_admin(db)
    provider_id = await _seed_provider_credential(db, "sk-untouched")

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        resp = await client.post("/api/admin/credentials/rekey")

    assert resp.status_code == 400, resp.text
    assert "PGCRYPTO_KEY_NEW" in resp.json()["detail"]

    still_old = await _decrypt(
        db,
        "SELECT pgp_sym_decrypt(api_key, :k) FROM llm_provider_credentials"
        " WHERE provider_id = :pid",
        {"k": OLD_KEY, "pid": provider_id},
    )
    assert still_old == "sk-untouched"


@pytest.mark.asyncio
async def test_rekey_with_blank_new_key_is_rejected(db, monkeypatch):
    """An empty PGCRYPTO_KEY_NEW must not be treated as "set".

    `os.environ.get` returns "" here, which is falsy — so the guard holds. This
    pins that: re-encrypting everything under an empty passphrase would be
    catastrophic and silent.
    """
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", "")
    admin = await _make_admin(db)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        resp = await client.post("/api/admin/credentials/rekey")

    assert resp.status_code == 400, resp.text


# ---------------------------------------------------------------------------
# rekey — the round trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rekey_reencrypts_provider_api_key_under_the_new_key(db, monkeypatch):
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    provider_id = await _seed_provider_credential(db, "sk-secret-value")

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        resp = await client.post("/api/admin/credentials/rekey")
    assert resp.status_code == 204, resp.text

    under_new = await _decrypt(
        db,
        "SELECT pgp_sym_decrypt(api_key, :k) FROM llm_provider_credentials"
        " WHERE provider_id = :pid",
        {"k": NEW_KEY, "pid": provider_id},
    )
    assert under_new == "sk-secret-value", "plaintext must survive the re-encryption"


@pytest.mark.asyncio
async def test_rekey_reencrypts_oauth_access_and_refresh_tokens(db, monkeypatch):
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    server_id = await _seed_oauth_token(db, admin.id, access="acc-123", refresh="ref-456")

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204

    row = (
        await db.execute(
            text(
                "SELECT pgp_sym_decrypt(access_token, :k) AS a,"
                "       pgp_sym_decrypt(refresh_token, :k) AS r"
                " FROM oauth_tokens WHERE user_id = :uid AND mcp_server_id = :sid"
            ),
            {"k": NEW_KEY, "uid": admin.id, "sid": server_id},
        )
    ).one()
    assert row.a == "acc-123"
    assert row.r == "ref-456"


@pytest.mark.asyncio
async def test_rekey_leaves_a_null_refresh_token_null(db, monkeypatch):
    """The CASE WHEN guard: a NULL column must stay NULL, not become ciphertext.

    pgp_sym_encrypt(NULL, key) yields NULL, but pgp_sym_decrypt of a
    wrongly-encrypted NULL would raise — so a regression here surfaces as a
    500 on the next token refresh, not at rekey time.
    """
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    server_id = await _seed_oauth_token(db, admin.id, access="acc-only", refresh=None)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204

    row = (
        await db.execute(
            text(
                "SELECT pgp_sym_decrypt(access_token, :k) AS a, refresh_token AS r"
                " FROM oauth_tokens WHERE user_id = :uid AND mcp_server_id = :sid"
            ),
            {"k": NEW_KEY, "uid": admin.id, "sid": server_id},
        )
    ).one()
    assert row.a == "acc-only"
    assert row.r is None


@pytest.mark.asyncio
async def test_rekey_leaves_null_mcp_server_secrets_null(db, monkeypatch):
    """mcp_servers has TWO nullable encrypted columns, both CASE-WHEN guarded.

    The common case is a server with neither set — most servers have no OAuth
    client secret and no static API key — so this is the path rekey takes on
    nearly every row in the table.
    """
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    server_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO mcp_servers (id, display_name, kind, base_url, enabled)"
            " VALUES (:id, :n, 'native_mcp', 'https://example.test', true)"
        ),
        {"id": server_id, "n": f"S {server_id}"},
    )

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204

    row = (
        await db.execute(
            text("SELECT oauth_client_secret, static_api_key FROM mcp_servers WHERE id = :id"),
            {"id": server_id},
        )
    ).one()
    assert row.oauth_client_secret is None
    assert row.static_api_key is None


@pytest.mark.asyncio
async def test_rekey_reencrypts_mcp_server_static_api_key(db, monkeypatch):
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    server_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO mcp_servers"
            " (id, display_name, kind, base_url, enabled, static_api_key)"
            " VALUES (:id, :n, 'native_mcp', 'https://example.test', true,"
            "         pgp_sym_encrypt(:secret, :k))"
        ),
        {"id": server_id, "n": f"S {server_id}", "secret": "static-abc", "k": OLD_KEY},
    )

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204

    got = await _decrypt(
        db,
        "SELECT pgp_sym_decrypt(static_api_key, :k) FROM mcp_servers WHERE id = :id",
        {"k": NEW_KEY, "id": server_id},
    )
    assert got == "static-abc"


@pytest.mark.asyncio
async def test_rekey_reencrypts_service_secrets(db, monkeypatch):
    """A service's secrets are under the platform key too: left
    behind, they would be unreadable after the rekey, silently (``load_values`` skips
    a value it cannot decrypt) - the service would run without them."""
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    server_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO mcp_servers (id, display_name, kind, enabled)"
            " VALUES (:id, :n, 'service', true)"
        ),
        {"id": server_id, "n": f"Svc {server_id}"},
    )
    await db.execute(
        text("INSERT INTO services (id, runtime) VALUES (:id, 'python')"), {"id": server_id}
    )
    await db.execute(
        text(
            "INSERT INTO service_secrets (service_id, name, value)"
            " VALUES (:id, 'API_KEY', pgp_sym_encrypt(:secret, :k))"
        ),
        {"id": server_id, "secret": "service-secret-abc", "k": OLD_KEY},
    )

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204

    got = await _decrypt(
        db,
        "SELECT pgp_sym_decrypt(value, :k) FROM service_secrets WHERE service_id = :id",
        {"k": NEW_KEY, "id": server_id},
    )
    assert got == "service-secret-abc"


@pytest.mark.asyncio
async def test_rekey_reencrypts_definition_source_tokens(db, monkeypatch):
    """A definition source's bearer token is under the platform key too: left
    behind it would be unreadable after the rekey. A source with no token is left alone."""
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    with_token, without = uuid.uuid4(), uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO definition_sources (id, display_name, base_url, token)"
            " VALUES (:id, 'With', 'https://a.example/', pgp_sym_encrypt(:t, :k))"
        ),
        {"id": with_token, "t": "source-token-abc", "k": OLD_KEY},
    )
    await db.execute(
        text(
            "INSERT INTO definition_sources (id, display_name, base_url)"
            " VALUES (:id, 'Without', 'https://b.example/')"
        ),
        {"id": without},
    )

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204

    got = await _decrypt(
        db,
        "SELECT pgp_sym_decrypt(token, :k) FROM definition_sources WHERE id = :id",
        {"k": NEW_KEY, "id": with_token},
    )
    assert got == "source-token-abc"
    assert (
        await db.execute(
            text("SELECT token FROM definition_sources WHERE id = :id"), {"id": without}
        )
    ).scalar_one() is None


@pytest.mark.asyncio
async def test_rekey_reencrypts_sandbox_runner_tokens(db, monkeypatch):
    """A sandbox runner's access token is under the platform key too: left behind it
    would be unreadable after the rekey. A runner with no token is left alone."""
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    with_token, without = uuid.uuid4(), uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO sandbox_runners (id, display_name, base_url, token, is_default)"
            " VALUES (:id, 'With', 'https://a.example/', pgp_sym_encrypt(:t, :k), true)"
        ),
        {"id": with_token, "t": "runner-token-abc", "k": OLD_KEY},
    )
    await db.execute(
        text(
            "INSERT INTO sandbox_runners (id, display_name, base_url)"
            " VALUES (:id, 'Without', 'https://b.example/')"
        ),
        {"id": without},
    )

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204

    got = await _decrypt(
        db,
        "SELECT pgp_sym_decrypt(token, :k) FROM sandbox_runners WHERE id = :id",
        {"k": NEW_KEY, "id": with_token},
    )
    assert got == "runner-token-abc"
    assert (
        await db.execute(text("SELECT token FROM sandbox_runners WHERE id = :id"), {"id": without})
    ).scalar_one() is None


@pytest.mark.asyncio
async def test_rekey_reencrypts_push_subscriptions_and_the_vapid_key(db, monkeypatch):
    """A notification device's endpoint and keys, and the install's VAPID private key, are under
    the platform key: left behind they would be unreadable after the rekey."""
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    sub_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO push_subscriptions (id, user_id, endpoint_hash, endpoint, p256dh, auth)"
            " VALUES (:id, :u, :h, pgp_sym_encrypt('https://push.example/ep', :k),"
            " pgp_sym_encrypt('p256-key', :k), pgp_sym_encrypt('auth-secret', :k))"
        ),
        {"id": sub_id, "u": admin.id, "h": "f" * 64, "k": OLD_KEY},
    )
    await db.execute(text("DELETE FROM push_vapid_keys"))
    await db.execute(
        text(
            "INSERT INTO push_vapid_keys (id, public_key, private_key)"
            " VALUES (1, 'pub', pgp_sym_encrypt('vapid-private', :k))"
        ),
        {"k": OLD_KEY},
    )

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204

    for column, expected in (
        ("endpoint", "https://push.example/ep"),
        ("p256dh", "p256-key"),
        ("auth", "auth-secret"),
    ):
        got = await _decrypt(
            db,
            f"SELECT pgp_sym_decrypt({column}, :k) FROM push_subscriptions WHERE id = :id",
            {"k": NEW_KEY, "id": sub_id},
        )
        assert got == expected
    assert (
        await _decrypt(
            db, "SELECT pgp_sym_decrypt(private_key, :k) FROM push_vapid_keys", {"k": NEW_KEY}
        )
        == "vapid-private"
    )


# ---------------------------------------------------------------------------
# rekey — the operational hazard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rekey_leaves_the_running_backend_unable_to_decrypt(db, monkeypatch):
    """⚠️ Pins a HAZARD, not a desirable behaviour.

    ``rekey``'s docstring says "Backend must be in dual-key mode". **There is no
    dual-key mode.** ``PGCRYPTO_KEY_NEW`` is read in exactly one place — the
    rekey handler itself. Every decryption path in the product
    (``identity/proxy.py``, ``identity/tokens.py``, ``providers/registry.py``,
    ``api/automations.py``, ``api/automation_webhooks.py``) reads only
    ``PGCRYPTO_KEY``.

    So the instant rekey succeeds, the running process can no longer decrypt
    anything it just re-encrypted: every OAuth token, provider API key and
    server secret is ciphertext under a key this process does not hold, until
    the operator restarts with ``PGCRYPTO_KEY=<new>``. ``clear_model_cache()``
    fires immediately after, flushing the warm entries that might otherwise
    have masked the outage for a few minutes.

    This test asserts the CURRENT behaviour so the outage window is visible in
    the suite rather than discovered mid-incident. **If a real dual-key mode is
    ever implemented, this test SHOULD fail** — that is the signal, and the fix
    is to delete it, not to weaken it.
    """
    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_admin(db)
    provider_id = await _seed_provider_credential(db, "sk-live-value")

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204

    # The key the running backend still holds (PGCRYPTO_KEY) no longer works.
    with pytest.raises(Exception) as exc:
        await _decrypt(
            db,
            "SELECT pgp_sym_decrypt(api_key, :k) FROM llm_provider_credentials"
            " WHERE provider_id = :pid",
            {"k": OLD_KEY, "pid": provider_id},
        )
    assert "Wrong key" in str(exc.value) or "corrupt data" in str(exc.value).lower()


# ---------------------------------------------------------------------------
# rekey — audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rekey_writes_an_audit_row_naming_every_table_it_touched(
    db, session_factory, monkeypatch
):
    """Append-only audit is a stated security invariant, and this operation
    rewrites every credential in the system — it is precisely the action an
    incident review needs a record of."""
    import asyncio

    monkeypatch.setenv("PGCRYPTO_KEY_NEW", NEW_KEY)
    admin = await _make_committed_admin(session_factory)
    await _seed_provider_credential(db, "sk-audited")

    before = asyncio.all_tasks()
    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rekey")).status_code == 204
    await asyncio.gather(*(asyncio.all_tasks() - before))

    action = (
        await db.execute(
            text(
                "SELECT action_type, confirmed_payload, tables_written"
                " FROM audit_admin_actions WHERE admin_user_id = :uid"
                " ORDER BY timestamp DESC LIMIT 1"
            ),
            {"uid": admin.id},
        )
    ).one()
    assert action.action_type == AdminActionType.CONFIG_FIX_APPLIED.value
    assert action.confirmed_payload["action"] == "rekey"
    assert set(action.tables_written) == {
        "oauth_tokens",
        "llm_provider_credentials",
        "mcp_servers",
        "service_secrets",
        "definition_sources",
        "sandbox_runners",
        "push_subscriptions",
        "push_vapid_keys",
    }


# ---------------------------------------------------------------------------
# rotate-oauth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rotate_oauth_deletes_every_token(db):
    """Destructive by design: forces every user to re-consent at next launch."""
    admin = await _make_admin(db)
    await _seed_oauth_token(db, admin.id, access="doomed", refresh="also-doomed")

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        resp = await client.post("/api/admin/credentials/rotate-oauth")

    assert resp.status_code == 204, resp.text
    remaining = (await db.execute(text("SELECT count(*) FROM oauth_tokens"))).scalar_one()
    assert remaining == 0


@pytest.mark.asyncio
async def test_rotate_oauth_does_not_touch_provider_credentials(db):
    """Scope guard: this deletes OAuth tokens only.

    LLM provider API keys are re-obtainable but not by the *user* — losing them
    is an admin re-entry job, so a widened DELETE here would be a much bigger
    incident than the one this endpoint is for.
    """
    admin = await _make_admin(db)
    provider_id = await _seed_provider_credential(db, "sk-must-survive")
    await _seed_oauth_token(db, admin.id, access="doomed", refresh=None)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rotate-oauth")).status_code == 204

    survived = await _decrypt(
        db,
        "SELECT pgp_sym_decrypt(api_key, :k) FROM llm_provider_credentials"
        " WHERE provider_id = :pid",
        {"k": OLD_KEY, "pid": provider_id},
    )
    assert survived == "sk-must-survive"


@pytest.mark.asyncio
async def test_rotate_oauth_writes_an_audit_row(db, session_factory):
    import asyncio

    admin = await _make_committed_admin(session_factory)
    await _seed_oauth_token(db, admin.id, access="doomed", refresh=None)

    before = asyncio.all_tasks()
    async with AsyncClient(
        transport=ASGITransport(app=_make_app(admin)), base_url="http://test"
    ) as client:
        assert (await client.post("/api/admin/credentials/rotate-oauth")).status_code == 204
    await asyncio.gather(*(asyncio.all_tasks() - before))

    action = (
        await db.execute(
            text(
                "SELECT confirmed_payload, tables_written FROM audit_admin_actions"
                " WHERE admin_user_id = :uid ORDER BY timestamp DESC LIMIT 1"
            ),
            {"uid": admin.id},
        )
    ).one()
    assert action.confirmed_payload["action"] == "rotate_oauth_all"
    assert action.tables_written == ["oauth_tokens"]
