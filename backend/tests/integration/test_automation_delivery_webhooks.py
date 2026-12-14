"""Integration tests for OUTBOUND delivery/webhook mint-on-compose.

Mirrors test_automation_webhooks.py's Group A (compose/mint HTTP contract)
for the INBOUND trigger webhook, flipped for the outbound delivery side:

  - POST /api/automations with a delivery/webhook block: 201, the response
    carries delivery_webhook_secret/_auth_type/_signature_header exactly
    once; the stored automation_delivery_webhooks row's encrypted_secret
    DECRYPTS BACK to the returned plaintext (never a one-way hash, unlike
    the inbound token mode — CollHive must send/sign with this secret).
  - delivery_target_url is required for a delivery/webhook automation (400
    if missing) and SSRF-validated (400 on a rejected target).
  - GET/list NEVER echo delivery_webhook_secret/_auth_type/_signature_header
    (all three NULL, unlike the inbound webhook's non-secret display
    fields) — no rotation endpoint exists yet.
  - A non-webhook delivery block (the seeded 'chat' block) ignores
    delivery_target_url entirely — control case.

DNS resolution (the SSRF guard's socket.getaddrinfo call) is mocked via a
stand-in for the ``socket`` name as imported into
backend/automations/delivery_webhook.py — patch-where-imported, per
docs/claude-roles/CLAUDE-CODER.md; the mocked module is the same regardless of how
create_automation imported ``validate_delivery_url`` (the function always
resolves ``socket`` via ITS OWN defining module's globals).
"""

from __future__ import annotations

import asyncio
import os
import socket as real_socket
import types
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.automations.delivery_webhook as delivery_webhook_mod
from backend.auth.jwt import get_current_user
from backend.automations.runner import _deliver_webhook
from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationDeliveryWebhook,
    AutomationInstance,
    AutomationStep,
)
from backend.db.models.identity import User
from backend.main import create_app
from backend.services._automations_engine import get_delivery_webhook_by_instance_step
from backend.services._conversations_persistence import create_conversation
from backend.tests.fixtures.persona_access import own_automation_persona_id
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

_PGCRYPTO_DEK = os.environ.get(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    from unittest.mock import patch

    from backend.db.seed import seed_automation_blocks

    test_factory = async_sessionmaker(create_async_engine(ASYNC_URL), expire_on_commit=False)
    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


@pytest.fixture(scope="module", autouse=True)
def webhook_delivery_block_id(seeded_blocks) -> uuid.UUID:
    """Create the one 'delivery/webhook' (token auth) block these tests
    compose from. Not seeded by default — admin-authored in real use."""

    async def _create() -> uuid.UUID:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            block = AutomationBlock(
                kind=AutomationBlockKind.DELIVERY,
                subtype="webhook",
                display_name="Outbound Webhook",
                description="POST the result to a user-supplied URL.",
                config={"auth_type": "token"},
                parameter_schema={},
                enabled=True,
            )
            session.add(block)
            await session.commit()
            await session.refresh(block)
            block_id = block.id
            await session.close()
        await engine.dispose()
        return block_id

    return asyncio.run(_create())


@pytest.fixture(scope="module", autouse=True)
def hmac_webhook_delivery_block_id(seeded_blocks) -> uuid.UUID:
    """The HMAC counterpart to webhook_delivery_block_id."""

    async def _create() -> uuid.UUID:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            block = AutomationBlock(
                kind=AutomationBlockKind.DELIVERY,
                subtype="webhook",
                display_name="Outbound Webhook (HMAC)",
                description="POST the result to a user-supplied URL, HMAC-signed.",
                config={"auth_type": "hmac", "signature_header": "X-CollHive-Signature"},
                parameter_schema={},
                enabled=True,
            )
            session.add(block)
            await session.commit()
            await session.refresh(block)
            block_id = block.id
            await session.close()
        await engine.dispose()
        return block_id

    return asyncio.run(_create())


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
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


@pytest.fixture(autouse=True)
def _mock_dns_to_public_ip(monkeypatch):
    """By default, every hostname the SSRF guard resolves in these tests
    maps to a public IP — individual tests override with
    ``_mock_dns_to_private_ip`` when they need to exercise the rejection
    path. Patches delivery_webhook.py's ``socket`` name (patch-where-
    imported), not the real ``socket`` module."""
    fake = types.SimpleNamespace(
        getaddrinfo=lambda host, port, proto=None: [
            (real_socket.AF_INET, real_socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
        IPPROTO_TCP=real_socket.IPPROTO_TCP,
    )
    monkeypatch.setattr(delivery_webhook_mod, "socket", fake)


def _mock_dns_to_private_ip(monkeypatch, ip: str = "10.0.0.5") -> None:
    fake = types.SimpleNamespace(
        getaddrinfo=lambda host, port, proto=None: [
            (real_socket.AF_INET, real_socket.SOCK_STREAM, 6, "", (ip, port))
        ],
        IPPROTO_TCP=real_socket.IPPROTO_TCP,
    )
    monkeypatch.setattr(delivery_webhook_mod, "socket", fake)


async def _make_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


def _make_app(user: User):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


async def _get_seeded_block(kind: str, subtype: str) -> AutomationBlock:
    fresh_engine = create_async_engine(ASYNC_URL)
    async with fresh_engine.connect() as conn:
        fresh_session = AsyncSession(bind=conn, expire_on_commit=False)
        result = await fresh_session.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == kind,
                AutomationBlock.subtype == subtype,
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
        block = result.scalar_one()
        await fresh_session.close()
    await fresh_engine.dispose()
    return block


# ===========================================================================
# Mint on compose
# ===========================================================================


@pytest.mark.asyncio
async def test_create_automation_with_webhook_delivery_mints_and_returns_secret_once(
    db, webhook_delivery_block_id
):
    """POST /api/automations with a delivery/webhook (token) block: 201, the
    response carries delivery_webhook_secret + delivery_webhook_auth_type
    exactly once, and the stored row's encrypted_secret DECRYPTS BACK to
    that exact plaintext (never a one-way hash — CollHive must send it on
    every future delivery)."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook delivery automation",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(webhook_delivery_block_id),
                "delivery_target_url": "https://example.com/hook",
            },
        )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["delivery_webhook_secret"] is not None
    assert body["delivery_webhook_auth_type"] == "token"
    assert body["delivery_webhook_signature_header"] is None

    row = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == uuid.UUID(body["id"])
            )
        )
    ).scalar_one()
    assert row.target_url == "https://example.com/hook"
    assert row.auth_type == "token"
    assert row.signature_header is None
    assert row.encrypted_secret != body["delivery_webhook_secret"].encode(), (
        "the plaintext secret must never be stored verbatim"
    )

    decrypted = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(:enc, :dek)"),
            {"enc": row.encrypted_secret, "dek": _PGCRYPTO_DEK},
        )
    ).scalar_one()
    assert decrypted == body["delivery_webhook_secret"], (
        "encrypted_secret must decrypt back to exactly the secret returned once"
    )


@pytest.mark.asyncio
async def test_create_automation_with_hmac_webhook_delivery_stores_encrypted_secret_and_header(
    db, hmac_webhook_delivery_block_id
):
    """POST /api/automations with a delivery/webhook (hmac) block: 201, the
    response carries delivery_webhook_auth_type='hmac' + the snapshotted
    delivery_webhook_signature_header; the stored row matches."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "HMAC webhook delivery automation",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(hmac_webhook_delivery_block_id),
                "delivery_target_url": "https://example.com/hook",
            },
        )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["delivery_webhook_auth_type"] == "hmac"
    assert body["delivery_webhook_signature_header"] == "X-CollHive-Signature"
    assert body["delivery_webhook_secret"] is not None

    row = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == uuid.UUID(body["id"])
            )
        )
    ).scalar_one()
    assert row.auth_type == "hmac"
    assert row.signature_header == "X-CollHive-Signature"
    assert row.encrypted_secret is not None


@pytest.mark.asyncio
async def test_create_automation_with_webhook_delivery_sets_step_id(db, webhook_delivery_block_id):
    """create_automation must set step_id on the
    minted automation_delivery_webhooks row (previously only migration
    0076's one-time backfill ever wrote it)."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook delivery step_id check",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(webhook_delivery_block_id),
                "delivery_target_url": "https://example.com/hook",
            },
        )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    body = resp.json()

    row = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == uuid.UUID(body["id"])
            )
        )
    ).scalar_one()
    assert row.step_id is not None, "step_id must be set on every row minted going forward"

    delivery_step_ids = {s["id"] for s in body["steps"] if s["role"] == "delivery"}
    assert str(row.step_id) in delivery_step_ids, (
        "step_id must point at the automation's delivery step"
    )


@pytest.mark.asyncio
async def test_delete_automation_with_delivery_webhook_end_to_end(db, webhook_delivery_block_id):
    """DELETE
    /api/automations/{id} on an automation with an outbound delivery webhook
    must succeed (204), not raise IntegrityError."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Delivery webhook automation to delete",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(webhook_delivery_block_id),
                "delivery_target_url": "https://example.com/hook",
            },
        )
        assert create_resp.status_code == 201
        auto_id = create_resp.json()["id"]

        del_resp = await client.delete(f"/api/automations/{auto_id}")
        assert del_resp.status_code == 204, (
            f"Expected 204, got {del_resp.status_code}: {del_resp.text}"
        )

    remaining_webhook = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == uuid.UUID(auto_id)
            )
        )
    ).scalar_one_or_none()
    assert remaining_webhook is None

    remaining_automation = await db.get(Automation, uuid.UUID(auto_id))
    assert remaining_automation is None


@pytest.mark.asyncio
async def test_create_webhook_delivery_missing_target_url_returns_400(
    db, webhook_delivery_block_id
):
    """delivery_target_url is REQUIRED for a delivery/webhook automation."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Missing target URL",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(webhook_delivery_block_id),
                # delivery_target_url intentionally omitted
            },
        )

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_create_webhook_delivery_ssrf_rejected_target_url_returns_400(
    db, webhook_delivery_block_id, monkeypatch
):
    """A delivery_target_url resolving to a private address is rejected at
    compose time (SSRF guard) → 400, and no row is persisted."""
    _mock_dns_to_private_ip(monkeypatch)
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "SSRF attempt",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(webhook_delivery_block_id),
                "delivery_target_url": "https://internal.example.com/hook",
            },
        )

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"

    rows = (await db.execute(select(AutomationDeliveryWebhook))).scalars().all()
    assert rows == [], "no automation_delivery_webhooks row must be created on a rejected URL"


@pytest.mark.asyncio
async def test_create_webhook_delivery_rejects_http_scheme_returns_400(
    db, webhook_delivery_block_id
):
    """A plain http:// delivery_target_url is rejected (https-only) → 400."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "HTTP scheme attempt",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(webhook_delivery_block_id),
                "delivery_target_url": "http://example.com/hook",
            },
        )

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "https://example.com:abc/hook",
        "https://[::1/hook",
    ],
    ids=["malformed_port", "malformed_ipv6_bracket"],
    # A third malformed shape — a hostname whose IDNA encoding fails (e.g.
    # an over-long label) — is deliberately NOT parametrized here: this
    # file's autouse `_mock_dns_to_public_ip` fixture replaces `socket`
    # entirely, so it never reaches the real `socket.getaddrinfo` call
    # whose IDNA encoding would raise. Covered with the REAL (unmocked)
    # socket module in backend/tests/unit/test_delivery_webhook.py::
    # test_rejects_hostname_that_fails_idna_encoding instead.
)
async def test_create_webhook_delivery_malformed_url_returns_400_not_500(
    db, webhook_delivery_block_id, bad_url
):
    """A MALFORMED delivery_target_url
    (as opposed to merely a rejected-but-well-formed one, covered above)
    previously escaped the SSRF guard's ``except OSError`` as a raw 500 —
    ``urlsplit()``/``.port`` raise ``ValueError``, IDNA encoding raises
    ``UnicodeError``. Must now be a clean 400, same as any other rejected
    URL, and persist nothing."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Malformed URL attempt",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(webhook_delivery_block_id),
                "delivery_target_url": bad_url,
            },
        )

    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"

    rows = (await db.execute(select(AutomationDeliveryWebhook))).scalars().all()
    assert rows == [], "no automation_delivery_webhooks row must be created on a malformed URL"


@pytest.mark.asyncio
async def test_create_chat_delivery_ignores_delivery_target_url(db):
    """Control: a non-webhook (chat) delivery block ignores
    delivery_target_url entirely — no automation_delivery_webhooks row, no
    delivery_webhook_* fields in the response, and the request is NOT
    rejected even though a (bogus) delivery_target_url was supplied."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    chat_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Chat delivery, bogus target url",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(chat_block.id),
                "delivery_target_url": "not a url at all",
            },
        )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["delivery_webhook_secret"] is None
    assert body["delivery_webhook_auth_type"] is None
    assert body["delivery_webhook_signature_header"] is None

    rows = (await db.execute(select(AutomationDeliveryWebhook))).scalars().all()
    assert rows == [], "a chat delivery block must never create a delivery webhook row"


# ===========================================================================
# GET/list NEVER echo the one-time delivery_webhook_* fields
# ===========================================================================


@pytest.mark.asyncio
async def test_get_and_list_never_echo_delivery_webhook_secret(db, webhook_delivery_block_id):
    """Unlike the inbound trigger webhook's non-secret display fields
    (webhook_url/webhook_auth_type — populated on every response), ALL
    THREE delivery_webhook_* fields are NULL on every GET/list — only the
    original create response ever carries them (no rotation endpoint yet)."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook delivery, get/list check",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(webhook_delivery_block_id),
                "delivery_target_url": "https://example.com/hook",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        automation_id = create_resp.json()["id"]
        assert create_resp.json()["delivery_webhook_secret"] is not None

        get_resp = await client.get(f"/api/automations/{automation_id}")
        list_resp = await client.get("/api/automations")

    assert get_resp.status_code == 200
    get_body = get_resp.json()
    assert get_body["delivery_webhook_secret"] is None
    assert get_body["delivery_webhook_auth_type"] is None
    assert get_body["delivery_webhook_signature_header"] is None

    assert list_resp.status_code == 200
    listed = next(a for a in list_resp.json() if a["id"] == automation_id)
    assert listed["delivery_webhook_secret"] is None
    assert listed["delivery_webhook_auth_type"] is None
    assert listed["delivery_webhook_signature_header"] is None


# ===========================================================================
# _deliver_webhook resolves by STEP, not
# automation (migration 0076).
#
# Two delivery/webhook steps on the SAME automation is not reachable via
# today's compose API (create_automation builds exactly one delivery step),
# so these tests build the graph directly against a real Postgres, the same
# way test_automation_engine_swap.py's ``_make_graph_automation`` does, and
# call ``_deliver_webhook`` directly — proving the real UNIQUE(step_id)
# constraint + the resolution query never collide across two rows sharing
# one automation_id.
# ===========================================================================


async def _make_two_webhook_delivery_steps(
    db: AsyncSession,
    automation: Automation,
    webhook_delivery_block_id: uuid.UUID,
    *,
    instance_id: uuid.UUID,
) -> tuple[AutomationStep, AutomationStep]:
    """Two DELIVERY/webhook steps on *automation*, each with its OWN
    automation_delivery_webhooks row (distinct target_url/secret), keyed by
    (instance_id, step_id) — mirrors create_automation's raw-SQL insert
    (encrypted_secret is never NULL, so it can't be an ORM insert-then-
    update). Both rows carry the SAME *instance_id* (migration 0095) — the invariant this test
    exists to prove is "two
    DIFFERENT steps on ONE instance resolve independently," which is a
    different axis from "two DIFFERENT instances sharing a step_id," so a
    single shared instance_id is the right fixture shape here."""
    step_a = AutomationStep(
        automation_id=automation.id,
        block_id=webhook_delivery_block_id,
        role=StepRole.DELIVERY,
        position=1,
        params={},
    )
    step_b = AutomationStep(
        automation_id=automation.id,
        block_id=webhook_delivery_block_id,
        role=StepRole.DELIVERY,
        position=2,
        params={},
    )
    db.add_all([step_a, step_b])
    await db.flush()

    insert_sql = text(
        "INSERT INTO automation_delivery_webhooks"
        " (id, automation_id, instance_id, step_id, target_url, auth_type, encrypted_secret,"
        "  signature_header)"
        " VALUES (:id, :automation_id, :instance_id, :step_id, :target_url, 'token',"
        "  pgp_sym_encrypt(:secret, :dek), NULL)"
    )
    await db.execute(
        insert_sql,
        {
            "id": str(uuid.uuid4()),
            "automation_id": str(automation.id),
            "instance_id": str(instance_id),
            "step_id": str(step_a.id),
            "target_url": "https://example.com/hook-a",
            "secret": "secret-a",
            "dek": _PGCRYPTO_DEK,
        },
    )
    await db.execute(
        insert_sql,
        {
            "id": str(uuid.uuid4()),
            "automation_id": str(automation.id),
            "instance_id": str(instance_id),
            "step_id": str(step_b.id),
            "target_url": "https://example.com/hook-b",
            "secret": "secret-b",
            "dek": _PGCRYPTO_DEK,
        },
    )
    await db.commit()
    return step_a, step_b


@pytest.mark.asyncio
async def test_deliver_webhook_two_steps_resolve_independently_no_shared_credential(
    db, webhook_delivery_block_id
):
    """Two delivery/webhook steps sharing one automation_id (AND the same
    instance_id) must each resolve their OWN row by (instance_id, step_id)
    — no MultipleResultsFound (which the old automation_id-only query would
    raise OUTSIDE its error boundary, crashing the run) and no cross-step
    credential leakage."""
    user = await _make_user(db)
    automation = Automation(
        user_id=user.id,
        display_name="Two webhook deliveries",
    )
    db.add(automation)
    await db.flush()

    instance = AutomationInstance(blueprint_id=automation.id, user_id=user.id)
    db.add(instance)
    await db.flush()

    step_a, step_b = await _make_two_webhook_delivery_steps(
        db, automation, webhook_delivery_block_id, instance_id=instance.id
    )
    conversation = await create_conversation(db, user.id, title="Monitoring")

    send_calls: list[dict] = []

    async def fake_send(**kwargs):
        send_calls.append(kwargs)

    with patch("backend.automations.runner.send_delivery_webhook", side_effect=fake_send):
        # Must not raise MultipleResultsFound for either step.
        await _deliver_webhook(
            db,
            automation,
            conversation,
            "Result A",
            instance_id=instance.id,
            step_id=step_a.id,
            automation_run_id=uuid.uuid4(),
        )
        await _deliver_webhook(
            db,
            automation,
            conversation,
            "Result B",
            instance_id=instance.id,
            step_id=step_b.id,
            automation_run_id=uuid.uuid4(),
        )

    assert len(send_calls) == 2, "each step's delivery must go through exactly once"
    by_url = {c["target_url"]: c for c in send_calls}
    assert set(by_url) == {"https://example.com/hook-a", "https://example.com/hook-b"}
    assert by_url["https://example.com/hook-a"]["secret"] == "secret-a"
    assert by_url["https://example.com/hook-b"]["secret"] == "secret-b"
    assert by_url["https://example.com/hook-a"]["payload"]["result"] == "Result A"
    assert by_url["https://example.com/hook-b"]["payload"]["result"] == "Result B"


@pytest.mark.asyncio
async def test_two_instances_of_shared_blueprint_resolve_independently_by_instance_step(
    db, webhook_delivery_block_id
):
    """Migration 0095 replaces the retired
        ``test_get_delivery_webhook_by_step_excludes_instance_scoped_row``, which pinned the
        NOW-DELETED tier-2
    step-only fallback (``get_delivery_webhook_by_step``). That fallback
    existed only because ``step_id`` used to be globally UNIQUE; migration 0095
    relaxed the key to ``(instance_id, step_id)`` specifically so a SECOND
    instance of a shared blueprint could mint its OWN row for the SAME
    ``step_id`` — this test pins exactly that shape, which the retired test
    could never have exercised (it would have violated the old UNIQUE
    constraint).

    Two REAL ``AutomationInstance`` rows of ONE blueprint, each with its own
    ``automation_delivery_webhooks`` row for the SAME ``step_id`` — the
    primary (instance, step)-keyed lookup must resolve each instance's own
    row and never leak the other's."""
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    blueprint = Automation(user_id=None, display_name="Shared webhook delivery blueprint")
    db.add(blueprint)
    await db.flush()

    instance_a = AutomationInstance(blueprint_id=blueprint.id, user_id=user_a.id)
    instance_b = AutomationInstance(blueprint_id=blueprint.id, user_id=user_b.id)
    db.add_all([instance_a, instance_b])
    await db.flush()

    step = AutomationStep(
        automation_id=blueprint.id,
        block_id=webhook_delivery_block_id,
        role=StepRole.DELIVERY,
        position=1,
        params={},
    )
    db.add(step)
    await db.flush()

    insert_sql = text(
        "INSERT INTO automation_delivery_webhooks"
        " (id, automation_id, instance_id, step_id, target_url, auth_type,"
        "  encrypted_secret, signature_header)"
        " VALUES (:id, :automation_id, :instance_id, :step_id, :target_url, 'token',"
        "  pgp_sym_encrypt(:secret, :dek), NULL)"
    )
    await db.execute(
        insert_sql,
        {
            "id": str(uuid.uuid4()),
            "automation_id": str(blueprint.id),
            "instance_id": str(instance_a.id),
            "step_id": str(step.id),
            "target_url": "https://example.com/hook-a",
            "secret": "secret-a",
            "dek": _PGCRYPTO_DEK,
        },
    )
    # Same step_id, a DIFFERENT instance_id — this INSERT would have
    # violated the old UNIQUE(step_id) constraint pre-migration-0095.
    await db.execute(
        insert_sql,
        {
            "id": str(uuid.uuid4()),
            "automation_id": str(blueprint.id),
            "instance_id": str(instance_b.id),
            "step_id": str(step.id),
            "target_url": "https://example.com/hook-b",
            "secret": "secret-b",
            "dek": _PGCRYPTO_DEK,
        },
    )
    await db.commit()

    found_a = await get_delivery_webhook_by_instance_step(db, instance_a.id, step.id)
    found_b = await get_delivery_webhook_by_instance_step(db, instance_b.id, step.id)
    assert found_a is not None and found_a.target_url == "https://example.com/hook-a"
    assert found_b is not None and found_b.target_url == "https://example.com/hook-b"
    assert found_a.id != found_b.id
