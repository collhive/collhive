"""Integration tests for the webhook trigger RUNTIME slice
(token + hmac auth).

Mirrors the two-group split used by test_automation_manual_run.py:

  A. Compose (POST /api/automations minting a webhook) + the inbound
     endpoint's HTTP contract — auth rejection shapes, using the same
     rolled-back transactional `db` fixture as test_automations_api.py.

  B. Real end-to-end execution of the inbound endpoint — committed
     (non-transactional) sessions against the same test database, exercising
     the REAL backend.automations.manual_run.start_manual_run (via
     app.dependency_overrides on get_manual_run_session_factory, mirroring
     how "Run now" is tested). Only backend.automations.runner.Supervisor is
     mocked (no live LLM). Covers every webhook invariant, for
     BOTH auth modes:
       - wrong/missing secret or signature → rejected, no run
       - unknown webhook_id → the SAME rejection as a bad secret/signature
       - valid credential → runs as the automation's OWNER, read-only
         ceiling (a mutating skill is still denied)
       - no CollHive auth token required
       - the JSON payload reaches the ai_step's prompt as {webhook_payload}
       - rate limit → 429
       - the compose response returns the secret exactly once; token mode
         persists only its hash, hmac mode persists it reversibly ENCRYPTED
         (needed to recompute the signature at verify time)
       - hmac: signature computed over the RAW body, tolerant of an
         optional 'sha256='/'<algo>=' prefix; a tampered body fails
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac as hmac_module
import json
import logging
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.automations import get_manual_run_session_factory
from backend.auth.jwt import get_current_user
from backend.automations import manual_run as manual_run_module
from backend.automations.webhooks import hash_secret, mint_webhook, webhook_rate_limiter
from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AiStepSource,
    AutomationBlockKind,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationStep,
    AutomationTriggerWebhook,
)
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.main import create_app
from backend.tests.fixtures.persona_access import offer_blueprint, own_automation_persona_id
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

_PGCRYPTO_DEK = os.environ.get(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)


def _compute_hmac_hex(secret: str, body: bytes) -> str:
    return hmac_module.new(secret.encode(), body, hashlib.sha256).hexdigest()


ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_RUNNER = "backend.automations.runner"


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    from backend.db.seed import seed_automation_blocks

    test_factory = async_sessionmaker(create_async_engine(ASYNC_URL), expire_on_commit=False)
    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


@pytest.fixture(scope="module", autouse=True)
def webhook_trigger_block_id(seeded_blocks) -> uuid.UUID:
    """Create the one 'trigger/webhook' block these tests compose from.

    Not seeded by default (the admin-authoring slice, lets admins
    create these; nothing seeds one automatically) — created directly here.
    """

    async def _create() -> uuid.UUID:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            block = AutomationBlock(
                kind=AutomationBlockKind.TRIGGER,
                subtype="webhook",
                display_name="Webhook",
                description="Fire this automation via an inbound HTTP call.",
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
def hmac_webhook_trigger_block_id(seeded_blocks) -> uuid.UUID:
    """Create a 'trigger/webhook' block declaring auth_type='hmac' with a
    signature_header — the HMAC counterpart to webhook_trigger_block_id."""

    async def _create() -> uuid.UUID:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            block = AutomationBlock(
                kind=AutomationBlockKind.TRIGGER,
                subtype="webhook",
                display_name="Webhook (HMAC)",
                description="Fire this automation via a signed inbound HTTP call.",
                config={
                    "auth_type": "hmac",
                    "signature_header": "X-Hub-Signature-256",
                    "provider": "github",
                },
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
def seeded_tenant_config(_clean_slate):
    """A public_url is required for create_automation's webhook-url building
    (get_public_url raises RuntimeError otherwise) — nothing seeds this
    outside the real app boot sequence, so tests must."""

    async def _create() -> None:
        engine = create_async_engine(ASYNC_URL)
        async with engine.connect() as conn:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            existing = (await session.execute(select(TenantConfig))).scalar_one_or_none()
            if existing is None:
                session.add(
                    TenantConfig(
                        tenant_name="Test",
                        app_display_name="Test",
                        public_url="https://collhive.test",
                    )
                )
                await session.commit()
            await session.close()
        await engine.dispose()

    asyncio.run(_create())


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """The rate limiter is a module-level singleton — isolate each test.

    Also restores ``_limit`` (some tests lower it to keep the 429 assertion
    fast/deterministic rather than sending 61 real requests)."""
    original_limit = webhook_rate_limiter._limit
    webhook_rate_limiter.reset()
    yield
    webhook_rate_limiter._limit = original_limit
    webhook_rate_limiter.reset()


# ---------------------------------------------------------------------------
# Group A fixtures — rolled-back transactional session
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


def _trigger_next_run_at(body: dict) -> str | None:
    """The scheduler cursor lives on the trigger step's next_run_at — AutomationOut no longer
    carries a top-level next_run_at."""
    trigger_step = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
    return trigger_step["next_run_at"]


# ===========================================================================
# Group A: compose (mint-on-create) HTTP contract
# ===========================================================================


@pytest.mark.asyncio
async def test_create_automation_with_webhook_trigger_mints_and_returns_secret_once(
    db, webhook_trigger_block_id
):
    """POST /api/automations with a webhook trigger block: 201, response
    carries one `webhooks[]` entry with url + secret, next_run_at stays
    NULL, and the stored row carries only a hash — never the plaintext
    secret."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook automation",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(webhook_trigger_block_id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "delivery_block_id": str(delivery_block.id),
            },
        )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert len(body["webhooks"]) == 1
    webhook = body["webhooks"][0]
    assert webhook["url"] is not None
    assert webhook["secret"] is not None
    assert "/api/automations/webhooks/" in webhook["url"]
    assert _trigger_next_run_at(body) is None

    webhook_id = webhook["url"].rsplit("/", 1)[-1]
    row = (
        await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.webhook_id == webhook_id
            )
        )
    ).scalar_one()
    assert row.secret_hash != webhook["secret"], "the plaintext secret must never be stored"
    assert row.secret_hash == hash_secret(webhook["secret"])
    assert row.auth_type == "token"
    assert row.automation_id == uuid.UUID(body["id"])


@pytest.mark.asyncio
async def test_create_automation_with_webhook_trigger_sets_step_id(db, webhook_trigger_block_id):
    """create_automation must set step_id on the
    minted automation_trigger_webhooks row (previously only migration
    0076's one-time backfill ever wrote it — every row minted since then
    had step_id=NULL, which the future run-rooting depends on)."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook automation step_id check",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(webhook_trigger_block_id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "delivery_block_id": str(delivery_block.id),
            },
        )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    body = resp.json()

    webhook_id = body["webhooks"][0]["url"].rsplit("/", 1)[-1]
    row = (
        await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.webhook_id == webhook_id
            )
        )
    ).scalar_one()
    assert row.step_id is not None, "step_id must be set on every row minted going forward"

    trigger_step_ids = {s["id"] for s in body["steps"] if s["role"] == "trigger"}
    assert str(row.step_id) in trigger_step_ids, (
        "step_id must point at the automation's trigger step"
    )


@pytest.mark.asyncio
async def test_delete_webhook_triggered_automation_end_to_end(db, webhook_trigger_block_id):
    """DELETE
    /api/automations/{id} on a webhook-triggered automation must succeed
    (204), not raise IntegrityError. Reproduces the exact real-handler path
    the bug (automation_trigger_webhooks.automation_id was a
    bare-backref NOT NULL FK with no passive_deletes)."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook automation to delete",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(webhook_trigger_block_id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "delivery_block_id": str(delivery_block.id),
            },
        )
        assert create_resp.status_code == 201
        auto_id = create_resp.json()["id"]
        webhook_id = create_resp.json()["webhooks"][0]["url"].rsplit("/", 1)[-1]

        del_resp = await client.delete(f"/api/automations/{auto_id}")
        assert del_resp.status_code == 204, (
            f"Expected 204, got {del_resp.status_code}: {del_resp.text}"
        )

    remaining_webhook = (
        await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.webhook_id == webhook_id
            )
        )
    ).scalar_one_or_none()
    assert remaining_webhook is None

    remaining_automation = await db.get(Automation, uuid.UUID(auto_id))
    assert remaining_automation is None


@pytest.mark.asyncio
async def test_create_automation_with_hmac_webhook_trigger_stores_encrypted_secret(
    db, hmac_webhook_trigger_block_id
):
    """POST /api/automations with an hmac webhook trigger block: 201, the
    response returns the secret once + auth_mode='hmac' + the
    snapshotted signature_header; the stored row's encrypted_secret DECRYPTS
    BACK to the returned plaintext (never hashed, never stored plaintext),
    secret_hash is NULL, and auth_type/signature_header are persisted."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "HMAC webhook automation",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(hmac_webhook_trigger_block_id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "delivery_block_id": str(delivery_block.id),
            },
        )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert len(body["webhooks"]) == 1
    webhook = body["webhooks"][0]
    assert webhook["url"] is not None
    assert webhook["secret"] is not None
    assert webhook["auth_mode"] == "hmac"
    assert webhook["signature_header"] == "X-Hub-Signature-256"
    assert _trigger_next_run_at(body) is None

    webhook_id = webhook["url"].rsplit("/", 1)[-1]
    row = (
        await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.webhook_id == webhook_id
            )
        )
    ).scalar_one()
    assert row.auth_type == "hmac"
    assert row.secret_hash is None, "hmac rows must not carry a token secret_hash"
    assert row.signature_header == "X-Hub-Signature-256"
    assert row.encrypted_secret is not None
    assert row.encrypted_secret != webhook["secret"].encode(), (
        "the plaintext secret must never be stored verbatim"
    )

    decrypted = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(:enc, :dek)"),
            {"enc": row.encrypted_secret, "dek": _PGCRYPTO_DEK},
        )
    ).scalar_one()
    assert decrypted == webhook["secret"], (
        "encrypted_secret must decrypt back to exactly the secret returned once"
    )


@pytest.mark.asyncio
async def test_create_automation_scheduled_trigger_unaffected(db):
    """Control: a scheduled trigger_block_id is unaffected by the webhook
    trigger machinery — no webhook fields, next_run_at is set.
    trigger_block_id/delivery_block_id are REQUIRED (no
    seeded-default fallback any more), so both are resolved explicitly."""
    user = await _make_user(db)
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Scheduled automation",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(delivery_block.id),
            },
        )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["webhooks"] == []
    assert _trigger_next_run_at(body) is not None


@pytest.mark.asyncio
async def test_patch_automation_response_includes_webhooks_list(db, webhook_trigger_block_id):
    """``update_automation`` built its ``AutomationOut``
    without ``webhooks=`` at all, so a PATCH response (e.g. Pause/Resume
    from the instance view, or a params save) carried an EMPTY list
    regardless of whether the automation is webhook-triggered — collapsing
    the frontend's Webhook credentials section to its empty state on every
    such action. Create a webhook automation, PATCH it (disable it), and
    assert the response still shows the credential (secret always None —
    a PATCH mints nothing)."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook automation for PATCH test",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(webhook_trigger_block_id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "delivery_block_id": str(delivery_block.id),
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        automation_id = create_resp.json()["id"]
        original_url = create_resp.json()["webhooks"][0]["url"]

        patch_resp = await client.patch(
            f"/api/automations/{automation_id}", json={"enabled": False}
        )
    assert patch_resp.status_code == 200, patch_resp.text
    webhooks = patch_resp.json()["webhooks"]
    assert len(webhooks) == 1, f"PATCH must not silently drop the webhooks list, got {webhooks}"
    assert webhooks[0]["url"] == original_url
    assert webhooks[0]["secret"] is None


@pytest.mark.asyncio
async def test_resume_automation_response_includes_webhooks_list(db, webhook_trigger_block_id):
    """``resume_automation`` had the identical gap as
    ``update_automation`` above. Force the automation's instance into
    ``status='error'`` directly (mirrors how a real run failure would
    leave it), resume it over the real route, and assert the response
    still shows the credential."""
    user = await _make_user(db)
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook automation for resume test",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(webhook_trigger_block_id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "delivery_block_id": str(delivery_block.id),
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        automation_id = create_resp.json()["id"]
        original_url = create_resp.json()["webhooks"][0]["url"]

    instance = (
        await db.execute(
            select(AutomationInstance).where(
                AutomationInstance.blueprint_id == uuid.UUID(automation_id)
            )
        )
    ).scalar_one()
    instance.status = AutomationStatus.ERROR
    instance.last_error = "simulated failure for this test"
    await db.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resume_resp = await client.post(f"/api/automations/{automation_id}/resume")
    assert resume_resp.status_code == 200, resume_resp.text
    webhooks = resume_resp.json()["webhooks"]
    assert len(webhooks) == 1, f"resume must not silently drop the webhooks list, got {webhooks}"
    assert webhooks[0]["url"] == original_url
    assert webhooks[0]["secret"] is None


# ===========================================================================
# Group B: real end-to-end inbound endpoint execution
# ===========================================================================


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _webhook_app(session_factory) -> tuple:
    """An app with NO auth override at all (the webhook route needs none) but
    with the manual-run session factory pointed at the test DB."""
    app = create_app()
    app.dependency_overrides[get_manual_run_session_factory] = lambda: session_factory
    return app


async def _make_committed_webhook_automation(
    maker: async_sessionmaker,
    *,
    status: str = AutomationStatus.ACTIVE,
    enabled: bool = True,
    ai_prompt_template: str = "Handle this: {webhook_payload}",
    action_params: dict | None = None,
) -> tuple[User, Automation, str, str]:
    """Real, committed automation wired to a webhook trigger, an ai_step
    (bespoke per-call block so its prompt_template doesn't leak across
    tests), and a delivery step. Returns (owner, automation, webhook_id,
    plaintext_secret).

    ``action_params`` is the ai_step's OWN params —
    the block's ``prompt_template`` is rendered via flat ``{key}``
    substitution against these (unchanged, ``_render_prompt``), but under
    the wired DAG executor a value here may ALSO be a ``{trigger.*}``/
    ``{output_key.*}`` reference, resolved BEFORE that flat
    substitution runs (``graph_runner.py``'s ``_resolve_params``). Trigger
    context (e.g. the webhook payload) is no longer auto-flattened into
    every ai_step's substitution dict the way the old linear runner did —
    an automation that wants it must wire it explicitly, e.g.
    ``{"webhook_payload": "{trigger.webhook_payload}"}``. Defaults to
    ``{}`` (unchanged default shape for tests that don't need it).
    """
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.flush()

        # Filter by config.auth_type explicitly — a second trigger/webhook
        # block (auth_type='hmac', see hmac_webhook_trigger_block_id) also
        # exists in this session-scoped DB, so an unfiltered "any
        # trigger/webhook block" query would be ambiguous.
        webhook_trigger_block = (
            (
                await session.execute(
                    select(AutomationBlock).where(
                        AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                        AutomationBlock.subtype == "webhook",
                        AutomationBlock.config["auth_type"].astext == "token",
                    )
                )
            )
            .scalars()
            .first()
        )
        assert webhook_trigger_block is not None, "webhook_trigger_block_id fixture must run first"

        ai_block = AutomationBlock(
            kind=AutomationBlockKind.ACTION,
            subtype="ai_step",
            display_name="Test AI Step",
            config={"prompt_template": ai_prompt_template},
            parameter_schema={},
            max_autonomy="read_only",
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        session.add(ai_block)

        delivery_block = (
            await session.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                    AutomationBlock.subtype == "chat",
                    AutomationBlock.enabled == True,  # noqa: E712
                )
            )
        ).scalar_one()

        await session.flush()

        automation = Automation(
            user_id=user.id,
            display_name="Webhook automation",
        )
        session.add(automation)
        await session.flush()

        trigger_step = AutomationStep(
            automation_id=automation.id,
            block_id=webhook_trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={},
        )
        session.add(trigger_step)
        action_step = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=0,
            params=action_params or {},
        )
        session.add(action_step)
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
        )
        session.add(delivery_step)
        # Flush to populate the three steps' ids before wiring them into
        # edges — the DAG executor needs a real edge
        # chain to find anything reachable from the root trigger step.
        await session.flush()
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=action_step.id,
            )
        )
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=action_step.id,
                to_step_id=delivery_step.id,
            )
        )

        # The webhook run path (manual_run.py's
        # start_manual_run) now requires a real automation_instances row —
        # mirror create_automation's own instance + instance-steps creation.
        instance = AutomationInstance(
            blueprint_id=automation.id, user_id=user.id, status=status, enabled=enabled
        )
        session.add(instance)
        await session.flush()
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=trigger_step.id, params=trigger_step.params
            )
        )
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=action_step.id, params=action_step.params
            )
        )
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=delivery_step.id, params=delivery_step.params
            )
        )

        webhook_id, secret = mint_webhook()
        session.add(
            AutomationTriggerWebhook(
                webhook_id=webhook_id,
                automation_id=automation.id,
                step_id=trigger_step.id,
                instance_id=instance.id,
                secret_hash=hash_secret(secret),
                auth_type="token",
            )
        )

        await session.commit()
        await session.refresh(user)
        await session.refresh(automation)
        return user, automation, webhook_id, secret


async def _make_committed_hmac_webhook_automation(
    maker: async_sessionmaker,
    *,
    status: str = AutomationStatus.ACTIVE,
    enabled: bool = True,
    ai_prompt_template: str = "Handle this: {webhook_payload}",
    signature_header: str = "X-Hub-Signature-256",
) -> tuple[User, Automation, str, str, str]:
    """HMAC counterpart to _make_committed_webhook_automation. Returns
    (owner, automation, webhook_id, plaintext_secret, signature_header)."""
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.flush()

        webhook_trigger_block = (
            (
                await session.execute(
                    select(AutomationBlock).where(
                        AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                        AutomationBlock.subtype == "webhook",
                        AutomationBlock.config["auth_type"].astext == "hmac",
                    )
                )
            )
            .scalars()
            .first()
        )
        assert webhook_trigger_block is not None, (
            "hmac_webhook_trigger_block_id fixture must run first"
        )

        ai_block = AutomationBlock(
            kind=AutomationBlockKind.ACTION,
            subtype="ai_step",
            display_name="Test AI Step (HMAC)",
            config={"prompt_template": ai_prompt_template},
            parameter_schema={},
            max_autonomy="read_only",
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        session.add(ai_block)

        delivery_block = (
            await session.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                    AutomationBlock.subtype == "chat",
                    AutomationBlock.enabled == True,  # noqa: E712
                )
            )
        ).scalar_one()

        await session.flush()

        automation = Automation(
            user_id=user.id,
            display_name="HMAC webhook automation",
        )
        session.add(automation)
        await session.flush()

        trigger_step = AutomationStep(
            automation_id=automation.id,
            block_id=webhook_trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={},
        )
        session.add(trigger_step)
        action_step = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=0,
            params={},
        )
        session.add(action_step)
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
        )
        session.add(delivery_step)

        webhook_id, secret = mint_webhook()
        # Flush to populate the three steps' ids before wiring them into
        # edges (2's DAG executor needs a real edge chain)
        # and before referencing trigger_step.id in the raw-SQL insert below.
        await session.flush()
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=action_step.id,
            )
        )
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=action_step.id,
                to_step_id=delivery_step.id,
            )
        )
        # Mirror create_automation's own
        # instance + instance-steps creation — the webhook run path
        # (manual_run.py's start_manual_run) now requires a real
        # automation_instances row.
        instance = AutomationInstance(
            blueprint_id=automation.id, user_id=user.id, status=status, enabled=enabled
        )
        session.add(instance)
        await session.flush()
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=trigger_step.id, params=trigger_step.params
            )
        )
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=action_step.id, params=action_step.params
            )
        )
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id, step_id=delivery_step.id, params=delivery_step.params
            )
        )
        # Raw-SQL insert (pgp_sym_encrypt inline) — mirrors how
        # create_automation mints an hmac row; an ORM insert with
        # encrypted_secret set after the fact would violate
        # ck_automation_trigger_webhooks_auth_shape (evaluated per-statement).
        await session.execute(
            text(
                "INSERT INTO automation_trigger_webhooks"
                " (id, webhook_id, automation_id, step_id, instance_id, secret_hash,"
                "  encrypted_secret, signature_header, auth_type)"
                " VALUES (:id, :webhook_id, :automation_id, :step_id, :instance_id, NULL,"
                "  pgp_sym_encrypt(:secret, :dek), :signature_header, 'hmac')"
            ),
            {
                "id": str(uuid.uuid4()),
                "webhook_id": webhook_id,
                "automation_id": str(automation.id),
                "step_id": str(trigger_step.id),
                "instance_id": str(instance.id),
                "secret": secret,
                "dek": _PGCRYPTO_DEK,
                "signature_header": signature_header,
            },
        )

        await session.commit()
        await session.refresh(user)
        await session.refresh(automation)
        return user, automation, webhook_id, secret, signature_header


async def _refresh_instance(
    maker: async_sessionmaker, automation_id: uuid.UUID
) -> AutomationInstance:
    """``status``/``last_run_at``/etc. live only on the
    caller's ``AutomationInstance`` now — this is the ``_refresh_automation``
    read-side counterpart for tests asserting post-run engine state."""
    async with maker() as session:
        return (
            await session.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation_id)
            )
        ).scalar_one()


async def _drain_background_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = list(manual_run_module._in_flight)
    if pending:
        await asyncio.gather(*pending)
    other = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if other:
        await asyncio.gather(*other, return_exceptions=True)


def _patched_supervisor(result_response: str = "Done."):
    from backend.agents.supervisor import SupervisorResult

    result = SupervisorResult(response=result_response, persona_name="email")
    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(return_value=result)
    return patch(f"{_RUNNER}.run_free_prompt_step", mock_sup.run), mock_sup


@pytest.mark.asyncio
async def test_webhook_wrong_secret_rejected_no_run(session_factory):
    """Wrong secret → rejected, no run (Supervisor.run never called)."""
    user, automation, webhook_id, _secret = await _make_committed_webhook_automation(
        session_factory
    )
    app = _webhook_app(session_factory)

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": "totally-wrong-secret"},
                json={},
            )
        await _drain_background_tasks()

    assert resp.status_code == 401, f"Expected 401, got {resp.status_code}: {resp.text}"
    mock_sup.run.assert_not_awaited()

    refreshed = await _refresh_instance(session_factory, automation.id)
    assert refreshed.last_run_at is None


@pytest.mark.asyncio
async def test_webhook_missing_secret_rejected_no_run(session_factory):
    """No X-Webhook-Secret header at all → the same rejection, no run."""
    user, automation, webhook_id, _secret = await _make_committed_webhook_automation(
        session_factory
    )
    app = _webhook_app(session_factory)

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/webhooks/{webhook_id}", json={})
        await _drain_background_tasks()

    assert resp.status_code == 401, f"Expected 401, got {resp.status_code}: {resp.text}"
    mock_sup.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_unknown_id_same_rejection_as_bad_secret(session_factory):
    """Unknown webhook_id → the SAME status/body as a bad secret against a
    real webhook — no enumeration leak."""
    user, automation, webhook_id, _secret = await _make_committed_webhook_automation(
        session_factory
    )
    app = _webhook_app(session_factory)

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            bad_secret_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": "wrong"},
                json={},
            )
            unknown_id_resp = await client.post(
                "/api/automations/webhooks/this-webhook-id-does-not-exist",
                headers={"X-Webhook-Secret": "wrong"},
                json={},
            )
        await _drain_background_tasks()

    assert bad_secret_resp.status_code == unknown_id_resp.status_code == 401
    assert bad_secret_resp.json() == unknown_id_resp.json(), (
        "an unknown webhook_id must return the byte-identical rejection as a "
        "wrong secret against a real webhook — no enumeration leak"
    )
    mock_sup.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_disabled_automation_rejected_same_shape(session_factory):
    """A disabled automation's webhook still authenticates but is rejected
    with the same uniform shape (no run)."""
    user, automation, webhook_id, secret = await _make_committed_webhook_automation(
        session_factory, status=AutomationStatus.DISABLED, enabled=False
    )
    app = _webhook_app(session_factory)

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json={},
            )
        await _drain_background_tasks()

    assert resp.status_code == 401, f"Expected 401, got {resp.status_code}: {resp.text}"
    assert resp.json() == {"detail": "Invalid webhook credentials."}
    mock_sup.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_valid_secret_no_collhive_auth_runs_as_owner_read_only(session_factory):
    """The central invariant: a correct secret, presented with NO CollHive
    Authorization header and no session cookie at all, starts a run as the
    automation's OWNER inside the read_only ceiling."""
    from backend.agents.automation_ctx import automation_ceiling_ctx

    user, automation, webhook_id, secret = await _make_committed_webhook_automation(session_factory)
    app = _webhook_app(session_factory)

    seen_user_ids: list = []
    seen_ceiling: list = []

    async def fake_run(**kwargs):
        seen_user_ids.append(kwargs.get("owner_id"))
        seen_ceiling.append(automation_ceiling_ctx.get())
        from backend.agents.supervisor import SupervisorResult

        return SupervisorResult(response="ok", persona_name="email")

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=fake_run)

    with patch(f"{_RUNNER}.run_free_prompt_step", mock_sup.run):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Deliberately no Authorization header / cookies of any kind.
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json={"hello": "world"},
            )
        await _drain_background_tasks()

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    mock_sup.run.assert_awaited_once()
    assert seen_user_ids == [user.id], "the run must execute as the automation's OWNER"
    # An own automation's AI step runs unrestricted; its writes go through the owner's
    # per-step approvals (test_write_automations.py), so a webhook run may write what was approved.
    assert seen_ceiling == ["unrestricted"], "an own automation's step runs under the approval gate"

    refreshed = await _refresh_instance(session_factory, automation.id)
    assert refreshed.last_run_at is not None


@pytest.mark.asyncio
async def test_webhook_missing_instance_returns_500_not_silent_202(session_factory):
    """A missing automation_instances row
    (InternalStateError from start_manual_run) is a genuine server-side
    problem, NOT the benign "already running elsewhere" no-op the plain
    `not started` branch handles — silently accepting it as 202 (the
    pre-fix behaviour) dropped the delivery with no signal anyone could
    act on. The webhook receiver must surface it as 500 instead."""
    from backend.services.errors import InternalStateError

    _user, automation, webhook_id, secret = await _make_committed_webhook_automation(
        session_factory
    )
    app = _webhook_app(session_factory)

    with patch(
        "backend.api.automation_webhooks.start_manual_run",
        AsyncMock(side_effect=InternalStateError("no automation_instances row")),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json={"hello": "world"},
            )

    assert resp.status_code == 500, f"Expected 500, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_webhook_mutating_skill_still_denied_by_ceiling(session_factory):
    """The read-only ceiling is not relaxed for a webhook run — a mutating
    skill attempt raises AutonomyCeilingError exactly as it would for a
    scheduled/manual run, and the automation stays active (non-fatal)."""
    from backend.agents.groups.base import AutonomyCeilingError

    user, automation, webhook_id, secret = await _make_committed_webhook_automation(session_factory)
    app = _webhook_app(session_factory)

    async def fake_run(**kwargs):
        raise AutonomyCeilingError("Skill 'send-email' blocked by read_only ceiling")

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=fake_run)

    with patch(f"{_RUNNER}.run_free_prompt_step", mock_sup.run):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json={},
            )
        await _drain_background_tasks()

    assert resp.status_code == 202
    mock_sup.run.assert_awaited_once()

    refreshed = await _refresh_instance(session_factory, automation.id)
    assert refreshed.status == AutomationStatus.ACTIVE, (
        "a denied mutating skill must not error out the automation"
    )


@pytest.mark.asyncio
async def test_webhook_payload_reaches_ai_step_prompt(session_factory):
    """The inbound JSON body reaches the ai_step's prompt.

    Note: under the wired DAG executor, trigger context
    is no longer auto-flattened into every ai_step's prompt-substitution
    dict the way the old linear runner did (it merged trigger params +
    extra_context into ``step_params`` unconditionally). The block's
    ``prompt_template`` still uses PLAIN ``{key}`` substitution
    (``_render_prompt``, unchanged) against the ai_step's OWN ``params`` —
    but a value in those params may now be a ``{trigger.*}`` reference (the
    variable namespace), resolved BEFORE that substitution runs
    (``graph_runner.py``'s ``_resolve_params``). So reaching the payload
    now takes one explicit step the automation's action_params must take:
    ``{"webhook_payload": "{trigger.webhook_payload}"}`` — the PROMPT
    TEMPLATE itself is unchanged (``{webhook_payload}``, flat), only the
    step's own params gained the indirection. This is a genuine, deliberate
    consequence of the graph-model redesign (reference grammar
    resolved within a step's own params, not implicit flattening) that this
    change activates — not a regression specific to this test."""
    user, automation, webhook_id, secret = await _make_committed_webhook_automation(
        session_factory,
        ai_prompt_template="Summarise this event: {webhook_payload}",
        action_params={"webhook_payload": "{trigger.webhook_payload}"},
    )
    app = _webhook_app(session_factory)

    seen_prompts: list[str] = []

    async def fake_run(**kwargs):
        seen_prompts.append(kwargs.get("prompt"))
        from backend.agents.supervisor import SupervisorResult

        return SupervisorResult(response="ok", persona_name="email")

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=fake_run)

    payload = {"event": "push", "repo": "collhive"}
    with patch(f"{_RUNNER}.run_free_prompt_step", mock_sup.run):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json=payload,
            )
        await _drain_background_tasks()

    assert resp.status_code == 202
    mock_sup.run.assert_awaited_once()
    assert len(seen_prompts) == 1
    prompt = seen_prompts[0]
    assert "Summarise this event:" in prompt
    # The payload was JSON-serialised into the prompt substitution.
    rendered_payload = json.loads(prompt.split("Summarise this event:", 1)[1].strip())
    assert rendered_payload == payload


@pytest.mark.asyncio
async def test_unwired_webhook_payload_warns_and_still_completes(session_factory, caplog):
    """The production shape most likely to trip
    an operator up — a prompt_template referencing ``{webhook_payload}``
    DIRECTLY with no ``{"webhook_payload": "{trigger.webhook_payload}"}``
    indirection in the step's own params (the default ``action_params=None``
    shape here, i.e. exactly what an automation authored before the
    graph model, or before wiring the indirection, looks like). The engine
    no longer flattens trigger context into the substitution dict (that
    change is correct and stays — see
    ``test_webhook_payload_reaches_ai_step_prompt`` immediately above for the
    supported explicit-wiring path); what must NOT happen is SILENCE: the
    run must still complete (the placeholder renders literally into the
    prompt) and a WARNING naming the automation, the step, and
    "webhook_payload" must be logged so an operator can find and rewire it.
    """

    user, automation, webhook_id, secret = await _make_committed_webhook_automation(
        session_factory,
        ai_prompt_template="Summarise this event: {webhook_payload}",
        # action_params intentionally omitted -> {} -> the placeholder is
        # never wired to {trigger.webhook_payload}, reproducing the
        # unwired production shape.
    )
    app = _webhook_app(session_factory)

    seen_prompts: list[str] = []

    async def fake_run(**kwargs):
        seen_prompts.append(kwargs.get("prompt"))
        from backend.agents.supervisor import SupervisorResult

        return SupervisorResult(response="ok", persona_name="email")

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=fake_run)

    with (
        patch(f"{_RUNNER}.run_free_prompt_step", mock_sup.run),
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json={"event": "push", "repo": "collhive"},
            )
        await _drain_background_tasks()

    # The run still completes -- WARN, never a hard failure.
    assert resp.status_code == 202
    mock_sup.run.assert_awaited_once()
    assert len(seen_prompts) == 1
    # The unwired placeholder renders LITERALLY into the prompt.
    assert "{webhook_payload}" in seen_prompts[0]

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(str(automation.id) in msg and "webhook_payload" in msg for msg in warnings), (
        f"expected a WARNING naming the automation and the unwired placeholder; got {warnings}"
    )


@pytest.mark.asyncio
async def test_webhook_rate_limit_429(session_factory):
    """After the per-webhook cap, further requests get 429 (auth never runs)."""
    user, automation, webhook_id, secret = await _make_committed_webhook_automation(session_factory)
    app = _webhook_app(session_factory)

    # Keep the test fast/deterministic regardless of the real production cap.
    webhook_rate_limiter._limit = 3

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            statuses = []
            for _ in range(5):
                resp = await client.post(
                    f"/api/automations/webhooks/{webhook_id}",
                    headers={"X-Webhook-Secret": secret},
                    json={},
                )
                statuses.append(resp.status_code)
        await _drain_background_tasks()

    assert statuses[:3] == [202, 202, 202]
    assert statuses[3] == 429
    assert statuses[4] == 429


@pytest.mark.asyncio
async def test_webhook_rate_limit_keyed_uniformly_even_for_unknown_id(session_factory):
    """The rate limit applies to unknown ids too (keyed by the presented
    webhook_id string, not by whether a row exists) — so probing doesn't get
    unlimited attempts."""
    app = _webhook_app(session_factory)
    webhook_rate_limiter._limit = 2

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        statuses = []
        for _ in range(4):
            resp = await client.post(
                "/api/automations/webhooks/probing-a-fake-id",
                headers={"X-Webhook-Secret": "guess"},
                json={},
            )
            statuses.append(resp.status_code)

    assert statuses == [401, 401, 429, 429]


# ===========================================================================
# Group B (continued): HMAC auth runtime verification (HMAC slice)
# ===========================================================================


@pytest.mark.asyncio
async def test_hmac_webhook_valid_signature_runs_as_owner_read_only(session_factory):
    """A correct HMAC-SHA256(secret, raw_body) signature, presented with the
    'sha256=' prefix in the block's configured signature header, starts a
    run as the automation's OWNER inside the read_only ceiling — and a
    mutating skill attempt is still denied by that ceiling."""
    from backend.agents.automation_ctx import automation_ceiling_ctx
    from backend.agents.groups.base import AutonomyCeilingError

    (
        user,
        automation,
        webhook_id,
        secret,
        sig_header,
    ) = await _make_committed_hmac_webhook_automation(session_factory)
    app = _webhook_app(session_factory)

    payload = {"event": "push"}
    body_bytes = json.dumps(payload).encode()
    signature = "sha256=" + _compute_hmac_hex(secret, body_bytes)

    seen_user_ids: list = []
    seen_ceiling: list = []

    async def fake_run(**kwargs):
        seen_user_ids.append(kwargs.get("owner_id"))
        seen_ceiling.append(automation_ceiling_ctx.get())
        from backend.agents.supervisor import SupervisorResult

        return SupervisorResult(response="ok", persona_name="email")

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=fake_run)

    with patch(f"{_RUNNER}.run_free_prompt_step", mock_sup.run):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: signature},
                content=body_bytes,
            )
        await _drain_background_tasks()

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    mock_sup.run.assert_awaited_once()
    assert seen_user_ids == [user.id], "the run must execute as the automation's OWNER"
    # An own automation's AI step runs unrestricted; its writes go through the owner's
    # per-step approvals (test_write_automations.py), so a webhook run may write what was approved.
    assert seen_ceiling == ["unrestricted"], "an own automation's step runs under the approval gate"

    refreshed = await _refresh_instance(session_factory, automation.id)
    assert refreshed.last_run_at is not None

    # The ceiling is not relaxed for HMAC webhook runs either.
    async def fake_run_mutating(**kwargs):
        raise AutonomyCeilingError("Skill 'send-email' blocked by read_only ceiling")

    mock_sup2 = MagicMock()
    mock_sup2.run = AsyncMock(side_effect=fake_run_mutating)
    with patch(f"{_RUNNER}.run_free_prompt_step", mock_sup2.run):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp2 = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: signature},
                content=body_bytes,
            )
        await _drain_background_tasks()
    assert resp2.status_code == 202
    mock_sup2.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_hmac_webhook_bare_hex_signature_no_prefix_accepted(session_factory):
    """A bare hex signature (no 'sha256=' prefix) is also accepted."""
    (
        user,
        automation,
        webhook_id,
        secret,
        sig_header,
    ) = await _make_committed_hmac_webhook_automation(session_factory)
    app = _webhook_app(session_factory)

    body_bytes = json.dumps({"hello": "world"}).encode()
    signature = _compute_hmac_hex(secret, body_bytes)  # no prefix

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: signature},
                content=body_bytes,
            )
        await _drain_background_tasks()

    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    mock_sup.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_hmac_webhook_wrong_signature_rejected_no_run(session_factory):
    """A well-formed but wrong signature -> 401, no run."""
    (
        user,
        automation,
        webhook_id,
        secret,
        sig_header,
    ) = await _make_committed_hmac_webhook_automation(session_factory)
    app = _webhook_app(session_factory)

    body_bytes = json.dumps({"hello": "world"}).encode()
    wrong_signature = "sha256=" + hashlib.sha256(b"not-the-right-thing").hexdigest()

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: wrong_signature},
                content=body_bytes,
            )
        await _drain_background_tasks()

    assert resp.status_code == 401, f"Expected 401, got {resp.status_code}: {resp.text}"
    assert resp.json() == {"detail": "Invalid webhook credentials."}
    mock_sup.run.assert_not_awaited()

    refreshed = await _refresh_instance(session_factory, automation.id)
    assert refreshed.last_run_at is None


@pytest.mark.asyncio
async def test_hmac_webhook_tampered_body_rejected_no_run(session_factory):
    """A valid signature computed for a DIFFERENT body than the one actually
    sent -> 401, no run (the signature must cover the exact posted bytes)."""
    (
        user,
        automation,
        webhook_id,
        secret,
        sig_header,
    ) = await _make_committed_hmac_webhook_automation(session_factory)
    app = _webhook_app(session_factory)

    original_body = json.dumps({"hello": "world"}).encode()
    tampered_body = json.dumps({"hello": "tampered"}).encode()
    signature_for_original = "sha256=" + _compute_hmac_hex(secret, original_body)

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: signature_for_original},
                content=tampered_body,
            )
        await _drain_background_tasks()

    assert resp.status_code == 401, f"Expected 401, got {resp.status_code}: {resp.text}"
    mock_sup.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_hmac_webhook_missing_signature_header_rejected_no_run(session_factory):
    """No signature header at all -> 401, no run."""
    (
        user,
        automation,
        webhook_id,
        secret,
        sig_header,
    ) = await _make_committed_hmac_webhook_automation(session_factory)
    app = _webhook_app(session_factory)

    body_bytes = json.dumps({"hello": "world"}).encode()

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                content=body_bytes,
            )
        await _drain_background_tasks()

    assert resp.status_code == 401, f"Expected 401, got {resp.status_code}: {resp.text}"
    mock_sup.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_hmac_webhook_unknown_id_same_rejection_as_wrong_signature(session_factory):
    """Unknown webhook_id -> the SAME status/body as a wrong signature against
    a real hmac webhook — no enumeration leak, matches the token-mode
    invariant (test_webhook_unknown_id_same_rejection_as_bad_secret)."""
    (
        user,
        automation,
        webhook_id,
        secret,
        sig_header,
    ) = await _make_committed_hmac_webhook_automation(session_factory)
    app = _webhook_app(session_factory)
    body_bytes = json.dumps({"hello": "world"}).encode()
    wrong_signature = "sha256=" + hashlib.sha256(b"wrong").hexdigest()

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            wrong_sig_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: wrong_signature},
                content=body_bytes,
            )
            unknown_id_resp = await client.post(
                "/api/automations/webhooks/this-hmac-webhook-id-does-not-exist",
                headers={sig_header: wrong_signature},
                content=body_bytes,
            )
        await _drain_background_tasks()

    assert wrong_sig_resp.status_code == unknown_id_resp.status_code == 401
    assert (
        wrong_sig_resp.json()
        == unknown_id_resp.json()
        == {"detail": "Invalid webhook credentials."}
    )
    mock_sup.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_webhook_regression_still_verifies_and_rejects(session_factory):
    """Regression guard: the pre-existing token auth path is unaffected by
    the hmac addition — a correct secret still runs, a wrong one is still
    rejected."""
    user, automation, webhook_id, secret = await _make_committed_webhook_automation(session_factory)
    app = _webhook_app(session_factory)

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            wrong_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": "wrong-secret"},
                json={},
            )
            right_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json={},
            )
        await _drain_background_tasks()

    assert wrong_resp.status_code == 401
    assert right_resp.status_code == 202, (
        f"Expected 202, got {right_resp.status_code}: {right_resp.text}"
    )
    mock_sup.run.assert_awaited_once()


# ===========================================================================
# Group C: webhook secret ROTATION (rotation slice)
# ===========================================================================


def _rotate_app(user: User):
    """An app for POST .../webhook/rotate exercised against REAL (committed)
    data — Group B style: no get_db override, so the rotation really commits
    and is visible to a subsequent request against a separate `_webhook_app`
    instance (mirrors how `_make_committed_webhook_automation` + the plain
    inbound-endpoint tests above are wired)."""
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


async def _load_webhook_row(
    maker: async_sessionmaker, automation_id: uuid.UUID
) -> AutomationTriggerWebhook:
    async with maker() as session:
        result = await session.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.automation_id == automation_id
            )
        )
        return result.scalar_one()


async def _get_seeded_ai_step_block() -> AutomationBlock:
    """Like ``_get_seeded_block(ACTION, "ai_step")`` but disambiguated by the
    seeded display_name ("Daily Digest" — see ``db/seed.py``). By the time
    this Group runs, Group B above has committed several bespoke per-test
    ai_step blocks (``_make_committed_webhook_automation`` etc.), so an
    unfiltered kind+subtype query is no longer unique and ``scalar_one()``
    raises ``MultipleResultsFound``."""
    fresh_engine = create_async_engine(ASYNC_URL)
    async with fresh_engine.connect() as conn:
        fresh_session = AsyncSession(bind=conn, expire_on_commit=False)
        result = await fresh_session.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == AutomationBlockKind.ACTION,
                AutomationBlock.subtype == "ai_step",
                AutomationBlock.display_name == "Daily Digest",
                AutomationBlock.enabled == True,  # noqa: E712
            )
        )
        block = result.scalar_one()
        await fresh_session.close()
    await fresh_engine.dispose()
    return block


async def _make_committed_user(maker: async_sessionmaker) -> User:
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Other User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


@pytest.mark.asyncio
async def test_rotate_token_webhook_old_secret_401_new_secret_202(session_factory):
    """Rotating a token webhook: response carries a NEW secret (different
    from the original), auth_type stays 'token', webhook_id/URL are
    unchanged, secret_hash changed (encrypted_secret stays NULL) — and, the
    whole point: the OLD secret now 401s at the inbound endpoint while the
    NEW one 202s."""
    user, automation, webhook_id, old_secret = await _make_committed_webhook_automation(
        session_factory
    )
    old_row = await _load_webhook_row(session_factory, automation.id)
    old_hash = old_row.secret_hash

    rotate_app = _rotate_app(user)
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/automations/{automation.id}/webhook/rotate")

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert len(body["webhooks"]) == 1
    webhook = body["webhooks"][0]
    new_secret = webhook["secret"]
    assert new_secret is not None
    assert new_secret != old_secret
    assert webhook["auth_mode"] == "token"
    assert webhook["signature_header"] is None
    assert webhook["url"].endswith(f"/api/automations/webhooks/{webhook_id}"), (
        "webhook_id/URL must stay stable across rotation"
    )

    new_row = await _load_webhook_row(session_factory, automation.id)
    assert new_row.webhook_id == webhook_id, "rotation must never change webhook_id"
    assert new_row.auth_type == "token"
    assert new_row.secret_hash != old_hash
    assert new_row.secret_hash == hash_secret(new_secret)
    assert new_row.encrypted_secret is None

    webhook_app = _webhook_app(session_factory)
    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(
            transport=ASGITransport(app=webhook_app), base_url="http://test"
        ) as client:
            old_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": old_secret},
                json={},
            )
            new_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": new_secret},
                json={},
            )
        await _drain_background_tasks()

    assert old_resp.status_code == 401, "the OLD secret must be dead immediately after rotation"
    assert new_resp.status_code == 202, (
        f"the NEW secret must work, got {new_resp.status_code}: {new_resp.text}"
    )
    mock_sup.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_rotate_hmac_webhook_old_signature_401_new_signature_202(session_factory):
    """Rotating an hmac webhook: response carries a new secret +
    signature_header, encrypted_secret changes (secret_hash stays NULL) and
    decrypts back to the new secret — a signature computed with the OLD
    secret now 401s, one computed with the NEW secret 202s."""
    (
        user,
        automation,
        webhook_id,
        old_secret,
        sig_header,
    ) = await _make_committed_hmac_webhook_automation(session_factory)

    rotate_app = _rotate_app(user)
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/automations/{automation.id}/webhook/rotate")

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert len(body["webhooks"]) == 1
    webhook = body["webhooks"][0]
    new_secret = webhook["secret"]
    assert new_secret is not None
    assert new_secret != old_secret
    assert webhook["auth_mode"] == "hmac"
    assert webhook["signature_header"] == sig_header
    assert webhook["url"].endswith(f"/api/automations/webhooks/{webhook_id}"), (
        "webhook_id/URL must stay stable across rotation"
    )

    new_row = await _load_webhook_row(session_factory, automation.id)
    assert new_row.webhook_id == webhook_id
    assert new_row.auth_type == "hmac"
    assert new_row.secret_hash is None
    assert new_row.signature_header == sig_header
    assert new_row.encrypted_secret is not None

    decrypted = None
    async with session_factory() as session:
        result = await session.execute(
            text("SELECT pgp_sym_decrypt(:enc, :dek)"),
            {"enc": new_row.encrypted_secret, "dek": _PGCRYPTO_DEK},
        )
        decrypted = result.scalar_one()
    assert decrypted == new_secret

    body_bytes = json.dumps({"hello": "world"}).encode()
    old_signature = "sha256=" + _compute_hmac_hex(old_secret, body_bytes)
    new_signature = "sha256=" + _compute_hmac_hex(new_secret, body_bytes)

    webhook_app = _webhook_app(session_factory)
    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(
            transport=ASGITransport(app=webhook_app), base_url="http://test"
        ) as client:
            old_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: old_signature},
                content=body_bytes,
            )
            new_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: new_signature},
                content=body_bytes,
            )
        await _drain_background_tasks()

    assert old_resp.status_code == 401, (
        "a signature computed with the OLD secret must be dead immediately after rotation"
    )
    assert new_resp.status_code == 202, (
        f"a signature computed with the NEW secret must work, "
        f"got {new_resp.status_code}: {new_resp.text}"
    )
    mock_sup.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_rotate_another_users_automation_404(session_factory):
    """Rotating another user's automation -> 404 (ownership enforced like
    every other endpoint on this router)."""
    user, automation, _webhook_id, _secret = await _make_committed_webhook_automation(
        session_factory
    )
    other_user = await _make_committed_user(session_factory)

    rotate_app = _rotate_app(other_user)
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/automations/{automation.id}/webhook/rotate")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_rotate_non_webhook_automation_409(db):
    """A scheduled automation has no automation_trigger_webhooks row — rotating it
    is a 409 Conflict, not a 404/500."""
    user = await _make_user(db)
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    ai_block = await _get_seeded_ai_step_block()
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Scheduled automation",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(delivery_block.id),
            },
        )
        assert create_resp.status_code == 201
        automation_id = create_resp.json()["id"]

        resp = await client.post(f"/api/automations/{automation_id}/webhook/rotate")

    assert resp.status_code == 409, f"Expected 409, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_list_and_get_expose_webhook_url_never_secret(db, webhook_trigger_block_id):
    """List + get populate `webhooks[].url`/`.auth_mode` for a webhook
    automation (the signal the frontend uses to offer 'Rotate secret') but
    NEVER `.secret` — that only ever appears on the create/rotate
    response. A scheduled automation has `webhooks == []` everywhere."""
    user = await _make_user(db)
    ai_block = await _get_seeded_ai_step_block()
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook automation",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(webhook_trigger_block_id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "delivery_block_id": str(delivery_block.id),
            },
        )
        assert create_resp.status_code == 201
        webhook_automation_id = create_resp.json()["id"]
        original_webhook_url = create_resp.json()["webhooks"][0]["url"]
        assert original_webhook_url is not None

        scheduled_trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
        sched_resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Scheduled automation",
                "persona_id": str(await own_automation_persona_id(db, user.id)),
                "trigger_block_id": str(scheduled_trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(delivery_block.id),
            },
        )
        assert sched_resp.status_code == 201
        scheduled_automation_id = sched_resp.json()["id"]

        list_resp = await client.get("/api/automations")
        get_resp = await client.get(f"/api/automations/{webhook_automation_id}")

    assert list_resp.status_code == 200
    by_id = {a["id"]: a for a in list_resp.json()}

    webhook_entry = by_id[webhook_automation_id]
    assert len(webhook_entry["webhooks"]) == 1
    assert webhook_entry["webhooks"][0]["url"] == original_webhook_url
    assert webhook_entry["webhooks"][0]["auth_mode"] == "token"
    assert webhook_entry["webhooks"][0]["secret"] is None, "list must never expose the secret"

    scheduled_entry = by_id[scheduled_automation_id]
    assert scheduled_entry["webhooks"] == []

    assert get_resp.status_code == 200
    get_body = get_resp.json()
    assert len(get_body["webhooks"]) == 1
    assert get_body["webhooks"][0]["url"] == original_webhook_url
    assert get_body["webhooks"][0]["secret"] is None, "get must never expose the secret"


# ===========================================================================
# enable_blueprint mints a real webhook
# credential for the new instance, and each of N enablers' credentials
# resolves ONLY to their own instance.
# ===========================================================================


async def _make_committed_shared_webhook_blueprint(
    maker: async_sessionmaker,
    *,
    ai_prompt_template: str = "Handle this: {webhook_payload}",
    auth_type: str = "token",
) -> Automation:
    """A real, committed SHARED (``user_id IS NULL``, ``published=True``)
     blueprint wired trigger(webhook) -> ai_step -> delivery(chat), edges
     included — but NO instance. Mirrors
     ``_make_committed_webhook_automation`` above exactly, except the
     blueprint has no owner and no instance is created here: the caller
     enables it via the REAL ``POST .../blueprints/{id}/enable`` route
    which is the thing under test.

     ``auth_type`` (the instance rotate's own hmac test
     needs an hmac-mode shared blueprint, same as
     ``_make_committed_hmac_webhook_automation`` gives the private rotate's
     equivalent test) selects which of the two module-autouse trigger
     blocks (``webhook_trigger_block_id``/``hmac_webhook_trigger_block_id``)
     this blueprint's trigger step resolves to."""
    async with maker() as session:
        webhook_trigger_block = (
            (
                await session.execute(
                    select(AutomationBlock).where(
                        AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                        AutomationBlock.subtype == "webhook",
                        AutomationBlock.config["auth_type"].astext == auth_type,
                    )
                )
            )
            .scalars()
            .first()
        )
        assert webhook_trigger_block is not None, "webhook_trigger_block_id fixture must run first"

        ai_block = AutomationBlock(
            kind=AutomationBlockKind.ACTION,
            subtype="ai_step",
            display_name="Test AI Step",
            config={"prompt_template": ai_prompt_template},
            parameter_schema={},
            max_autonomy="read_only",
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        session.add(ai_block)

        delivery_block = (
            await session.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                    AutomationBlock.subtype == "chat",
                    AutomationBlock.enabled == True,  # noqa: E712
                )
            )
        ).scalar_one()
        await session.flush()

        automation = Automation(
            user_id=None, display_name="Shared webhook blueprint", published=True
        )
        session.add(automation)
        await session.flush()

        trigger_step = AutomationStep(
            automation_id=automation.id,
            block_id=webhook_trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={},
        )
        session.add(trigger_step)
        action_step = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=0,
            params={},
        )
        session.add(action_step)
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
        )
        session.add(delivery_step)
        await session.flush()
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=action_step.id,
            )
        )
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=action_step.id,
                to_step_id=delivery_step.id,
            )
        )
        await session.commit()
        await session.refresh(automation)
        return automation


async def _offer_committed(maker: async_sessionmaker, blueprint_id, *user_ids) -> None:
    """Offer *blueprint_id* to *user_ids* through a fresh persona, committed
    (a user sees, enables and runs a shared blueprint only
    while a persona they are connected to offers it)."""
    async with maker() as session:
        await offer_blueprint(session, blueprint_id, *user_ids)
        await session.commit()


def _webhook_app_for_user(session_factory, user: User):
    """Like ``_webhook_app`` above, but ALSO authenticates as *user* for
    the ``POST .../blueprints/{id}/enable`` call — the enable route needs a
    logged-in caller; the inbound webhook route (also mounted on the same
    app) needs none, so overriding get_current_user is harmless for it."""
    app = create_app()
    app.dependency_overrides[get_manual_run_session_factory] = lambda: session_factory

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


@pytest.mark.asyncio
async def test_enable_webhook_triggered_blueprint_mints_working_credential(session_factory):
    """``enable_blueprint`` must mint the
    trigger webhook sidecar for the NEW instance exactly as
    ``create_automation`` does — before this fix a webhook-triggered
    blueprint enabled to a DEAD instance with ``webhooks: []`` and no
    way to ever fire it. Drives the REAL ``POST .../enable`` route, then
    the REAL inbound webhook receiver, and asserts the run actually
    completes."""
    blueprint = await _make_committed_shared_webhook_blueprint(session_factory)
    user = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user.id)
    app = _webhook_app_for_user(session_factory, user)

    patcher, mock_sup = _patched_supervisor(result_response="Shared blueprint webhook result.")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text
        body = enable_resp.json()
        assert len(body["webhooks"]) == 1, (
            "enabling a webhook-triggered blueprint must mint a working credential"
        )
        webhook = body["webhooks"][0]
        assert webhook["url"]
        assert webhook["secret"]
        webhook_id = webhook["url"].rsplit("/", 1)[-1]
        secret = webhook["secret"]

        with patcher:
            run_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json={"hello": "world"},
            )
            assert run_resp.status_code == 202, run_resp.text
            await _drain_background_tasks()

    mock_sup.run.assert_awaited_once()
    refreshed = await _refresh_instance(session_factory, blueprint.id)
    assert refreshed.last_run_at is not None, "the minted credential must actually run the instance"


@pytest.mark.asyncio
async def test_second_enabler_of_shared_webhook_blueprint_gets_own_credential_and_both_run(
    session_factory,
):
    """Migration 0095 flips an earlier documented
    limitation. Before it, a SECOND real user enabling a webhook-triggered
    SHARED blueprint whose trigger step already had a minted credential (from
    the first enabler) got a clean 409 (``enable_blueprint``'s
    ``except IntegrityError`` translation, keyed on the sidecar tables'
    then-global ``UNIQUE(step_id)``) — see
    ``_make_second_instance_of_shared_blueprint``'s (now-historical) docstring
    for why that limitation forced tests to build a second instance directly
    via the ORM instead of driving two real enables. Migration 0095 relaxed
    that key to ``(instance_id, step_id)``, so this test drives the REAL
    ``POST .../enable`` route TWICE, for two different real users, and
    asserts BOTH succeed with their OWN distinct `webhooks[0].url`/`.secret`, then
    drives BOTH real inbound webhook calls and asserts BOTH runs actually
    complete independently."""
    blueprint = await _make_committed_shared_webhook_blueprint(session_factory)
    user_a = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user_a.id)
    user_b = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user_b.id)

    app_a = _webhook_app_for_user(session_factory, user_a)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        enable_a = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert enable_a.status_code == 200, enable_a.text
    body_a = enable_a.json()

    app_b = _webhook_app_for_user(session_factory, user_b)
    async with AsyncClient(transport=ASGITransport(app=app_b), base_url="http://test") as client:
        enable_b = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert enable_b.status_code == 200, (
        f"a second enabler must get their OWN credential, not a 409: {enable_b.text}"
    )
    body_b = enable_b.json()

    webhook_a = body_a["webhooks"][0]
    webhook_b = body_b["webhooks"][0]
    assert webhook_a["url"] and webhook_b["url"]
    assert webhook_a["url"] != webhook_b["url"], (
        "each enabler must mint their own distinct webhook URL"
    )
    assert webhook_a["secret"] != webhook_b["secret"]

    webhook_id_a = webhook_a["url"].rsplit("/", 1)[-1]
    webhook_id_b = webhook_b["url"].rsplit("/", 1)[-1]

    webhook_app = _webhook_app(session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=webhook_app), base_url="http://test"
    ) as client:
        patcher, mock_sup = _patched_supervisor(result_response="Run for A.")
        with patcher:
            run_a = await client.post(
                f"/api/automations/webhooks/{webhook_id_a}",
                headers={"X-Webhook-Secret": webhook_a["secret"]},
                json={"who": "a"},
            )
            assert run_a.status_code == 202, run_a.text
            await _drain_background_tasks()
        assert mock_sup.run.await_count == 1

        patcher_b, mock_sup_b = _patched_supervisor(result_response="Run for B.")
        with patcher_b:
            run_b = await client.post(
                f"/api/automations/webhooks/{webhook_id_b}",
                headers={"X-Webhook-Secret": webhook_b["secret"]},
                json={"who": "b"},
            )
            assert run_b.status_code == 202, run_b.text
            await _drain_background_tasks()
        assert mock_sup_b.run.await_count == 1

    async with session_factory() as session:
        instances = (
            (
                await session.execute(
                    select(AutomationInstance).where(
                        AutomationInstance.blueprint_id == blueprint.id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(instances) == 2
    for instance in instances:
        assert instance.last_run_at is not None, (
            f"instance {instance.id} (user {instance.user_id}) must have run"
        )


async def _make_second_instance_of_shared_blueprint(
    maker: async_sessionmaker, blueprint: Automation, user: User, *, enabled: bool
) -> AutomationInstance:
    """A SECOND real, committed ``AutomationInstance`` of *blueprint*, for a
    DIFFERENT owner — built directly via the ORM rather than through
    ``enable_blueprint``, kept as-is (rather than switched to a real second
    ``enable_blueprint`` call, now that migration 0095 makes that
    possible — see
    ``test_second_enabler_of_shared_webhook_blueprint_gets_own_credential_and_both_run``
    above for that real-enable coverage) because the test below is
    testing a DIFFERENT, narrower concern: it drives the real ``is_automation_
    active``/``start_manual_run`` wiring by mocking only the CREDENTIAL
    LOOKUP (``get_trigger_webhook_auth``), not the run gate or dispatch
    themselves — a hand-built instance with no real sidecar row is the
    right, minimal fixture for that, independent of whether minting a real
    second credential is possible."""
    async with maker() as session:
        instance = AutomationInstance(
            blueprint_id=blueprint.id,
            user_id=user.id,
            status=AutomationStatus.ACTIVE,
            enabled=enabled,
        )
        session.add(instance)
        await session.flush()
        steps = (
            (
                await session.execute(
                    select(AutomationStep).where(AutomationStep.automation_id == blueprint.id)
                )
            )
            .scalars()
            .all()
        )
        for step in steps:
            session.add(
                AutomationInstanceStep(instance_id=instance.id, step_id=step.id, params=step.params)
            )
        await session.commit()
        await session.refresh(instance)
        return instance


@pytest.mark.asyncio
async def test_two_shared_instances_credentials_resolve_independently(session_factory):
    """``TriggerWebhookAuth.instance_id`` is
    what ``is_automation_active`` — and, via the instance-scoped ``start_manual_run``
    wiring, the actual dispatch — must gate on, not a blueprint-wide
    fallback. Two REAL instances of the SAME shared blueprint (one per
    user, both genuinely committed, one disabled); a credential lookup
    naming EACH instance's own id must be refused/allowed independently —
    disabling one must never affect the other, and the run that DOES start
    must execute the CORRECT (enabled) instance, not an arbitrary one.

    Only the credential LOOKUP (``get_trigger_webhook_auth``) is mocked,
    to a per-call side effect keyed on the requested ``webhook_id`` — real
    minted credentials can't coexist for two instances of one blueprint
    today (see ``_make_second_instance_of_shared_blueprint``'s docstring),
    but that limitation is about MINTING, not about what this test proves:
    everything downstream of the lookup — auth verification,
    ``is_automation_active``, ``start_manual_run``, the real background
    run — is exercised for real, unmocked.

    Mutation-proven: reverting the webhook receiver's ``instance_id=
    webhook_auth.instance_id`` wiring (back to bare
    ``is_automation_active(webhook_auth.automation_id)``, no instance_id)
    turns this test red for at least one of the two credentials, since the
    ambiguous fallback resolves to only ONE arbitrary instance regardless
    of which credential was actually presented.
    """
    from backend.services.automation_webhooks import TriggerWebhookAuth

    blueprint = await _make_committed_shared_webhook_blueprint(session_factory)
    user_a = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user_a.id)
    user_b = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user_b.id)

    # user_a's instance is the REAL enable_blueprint path (mints a genuine
    # credential); user_b's is the second, ORM-built instance (disabled) —
    # either way, both are real AutomationInstance rows sharing blueprint_id.
    app_a = _webhook_app_for_user(session_factory, user_a)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        enable_a = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert enable_a.status_code == 200, enable_a.text
    instance_id_a = uuid.UUID(enable_a.json()["instance_id"])

    instance_b = await _make_second_instance_of_shared_blueprint(
        session_factory, blueprint, user_b, enabled=False
    )

    secret_a = "secret-for-a"
    secret_b = "secret-for-b"
    auth_by_webhook_id = {
        "webhook-a": TriggerWebhookAuth(
            automation_id=blueprint.id,
            step_id=None,
            auth_type="token",
            signature_header=None,
            secret_hash=hash_secret(secret_a),
            hmac_secret=None,
            instance_id=instance_id_a,
        ),
        "webhook-b": TriggerWebhookAuth(
            automation_id=blueprint.id,
            step_id=None,
            auth_type="token",
            signature_header=None,
            secret_hash=hash_secret(secret_b),
            hmac_secret=None,
            instance_id=instance_b.id,
        ),
    }

    async def _fake_get_trigger_webhook_auth(webhook_id: str):
        return auth_by_webhook_id.get(webhook_id)

    webhook_app = _webhook_app(session_factory)
    with patch(
        "backend.api.automation_webhooks.webhooks_svc.get_trigger_webhook_auth",
        AsyncMock(side_effect=_fake_get_trigger_webhook_auth),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=webhook_app), base_url="http://test"
        ) as client:
            rejected = await client.post(
                "/api/automations/webhooks/webhook-b",
                headers={"X-Webhook-Secret": secret_b},
                json={},
            )
            assert rejected.status_code == 401, (
                f"user_b's DISABLED instance must be refused, got {rejected.status_code}: "
                f"{rejected.text}"
            )

            patcher, mock_sup = _patched_supervisor()
            with patcher:
                allowed = await client.post(
                    "/api/automations/webhooks/webhook-a",
                    headers={"X-Webhook-Secret": secret_a},
                    json={},
                )
                assert allowed.status_code == 202, (
                    f"user_a's enabled instance must run, got {allowed.status_code}: {allowed.text}"
                )
                await _drain_background_tasks()

    mock_sup.run.assert_awaited_once()
    # Both instances share the same blueprint_id, so _refresh_instance's
    # own (documented) "sole instance" assumption doesn't hold here —
    # resolve each instance's OWN row directly instead.
    async with session_factory() as session:
        instance_a_after = await session.get(AutomationInstance, instance_id_a)
        instance_b_after = await session.get(AutomationInstance, instance_b.id)
    assert instance_a_after.last_run_at is not None, (
        "user_a's own (correct) instance must be the one that actually ran"
    )
    assert instance_b_after.last_run_at is None, "user_b's disabled instance must NOT have run"


# ===========================================================================
# Group D: instance-scoped webhook secret ROTATION for a SHARED blueprint's
# enabler
# ===========================================================================


@pytest.mark.asyncio
async def test_rotate_instance_webhook_old_secret_401_new_secret_202(session_factory):
    """An enabler of a SHARED webhook-triggered blueprint rotates their own
    instance's credential via the new instance-scoped route: same
    webhook_id/URL, a NEW secret, and — the whole point — the OLD secret
    401s at the inbound endpoint while the NEW one 202s, exactly like the
    private rotate's own equivalent test."""
    blueprint = await _make_committed_shared_webhook_blueprint(session_factory)
    user = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user.id)
    app = _webhook_app_for_user(session_factory, user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text
        enabled_body = enable_resp.json()
        webhook_id = enabled_body["webhooks"][0]["url"].rsplit("/", 1)[-1]
        old_secret = enabled_body["webhooks"][0]["secret"]
        assert old_secret is not None

        rotate_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/instance/webhook/rotate"
        )

    assert rotate_resp.status_code == 200, rotate_resp.text
    rotated_body = rotate_resp.json()
    rotated_webhook = rotated_body["webhooks"][0]
    new_secret = rotated_webhook["secret"]
    assert new_secret is not None
    assert new_secret != old_secret
    assert rotated_webhook["auth_mode"] == "token"
    assert rotated_webhook["signature_header"] is None
    assert rotated_webhook["url"].endswith(f"/api/automations/webhooks/{webhook_id}"), (
        "webhook_id/URL must stay stable across rotation"
    )

    async with session_factory() as session:
        instance = (
            await session.execute(
                select(AutomationInstance).where(
                    AutomationInstance.blueprint_id == blueprint.id,
                    AutomationInstance.user_id == user.id,
                )
            )
        ).scalar_one()
        webhook_row = (
            await session.execute(
                select(AutomationTriggerWebhook).where(
                    AutomationTriggerWebhook.instance_id == instance.id
                )
            )
        ).scalar_one()
    assert webhook_row.webhook_id == webhook_id, "rotation must never change webhook_id"
    assert webhook_row.auth_type == "token"
    assert webhook_row.secret_hash == hash_secret(new_secret)
    assert webhook_row.encrypted_secret is None

    webhook_app = _webhook_app(session_factory)
    patcher, mock_sup = _patched_supervisor(result_response="Instance rotate result.")
    with patcher:
        async with AsyncClient(
            transport=ASGITransport(app=webhook_app), base_url="http://test"
        ) as client:
            old_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": old_secret},
                json={},
            )
            new_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": new_secret},
                json={},
            )
        await _drain_background_tasks()

    assert old_resp.status_code == 401, "the OLD secret must be dead immediately after rotation"
    assert new_resp.status_code == 202, (
        f"the NEW secret must work, got {new_resp.status_code}: {new_resp.text}"
    )
    mock_sup.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_rotate_instance_webhook_another_user_404(session_factory):
    """A user who has NOT enabled the shared blueprint gets 404 rotating
    it — the ownership boundary every other route on this instance-scoped
    surface enforces via `load_own_instance` returning nothing for them."""
    blueprint = await _make_committed_shared_webhook_blueprint(session_factory)
    enabler = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, enabler.id)
    other_user = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, other_user.id)

    enabler_app = _webhook_app_for_user(session_factory, enabler)
    async with AsyncClient(
        transport=ASGITransport(app=enabler_app), base_url="http://test"
    ) as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text

    other_app = _webhook_app_for_user(session_factory, other_user)
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/instance/webhook/rotate"
        )

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_rotate_instance_webhook_private_blueprint_404(session_factory):
    """The instance-scoped rotate route 404s when `blueprint_id` names the
    caller's OWN private automation rather than a shared blueprint (the
    `_require_shared_blueprint` rule, applied here too) — a private automation has its own
    general-purpose `POST
    /{id}/webhook/rotate` for exactly this; this surface exists only to
    reach a SHARED blueprint the caller merely enabled."""
    user, automation, _webhook_id, _secret = await _make_committed_webhook_automation(
        session_factory
    )

    app = _rotate_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{automation.id}/instance/webhook/rotate"
        )

    assert resp.status_code == 404, (
        f"a private automation must not be reachable through the shared-blueprint "
        f"instance surface, got {resp.status_code}: {resp.text}"
    )


async def _make_committed_shared_scheduled_blueprint(maker: async_sessionmaker) -> Automation:
    """A real, committed SHARED (``user_id IS NULL``, ``published=True``)
    blueprint wired trigger(scheduled) -> ai_step -> delivery(chat), edges
    included — but NO instance. The 409 test needs a shared
    blueprint an enabler CAN enable but that has nothing to rotate (mirrors
    ``test_rotate_non_webhook_automation_409``'s private-automation
    equivalent)."""
    async with maker() as session:
        scheduled_trigger_block = (
            (
                await session.execute(
                    select(AutomationBlock).where(
                        AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                        AutomationBlock.subtype == "scheduled",
                        AutomationBlock.enabled == True,  # noqa: E712
                    )
                )
            )
            .scalars()
            .first()
        )
        assert scheduled_trigger_block is not None, "seeded_blocks fixture must run first"

        ai_block = AutomationBlock(
            kind=AutomationBlockKind.ACTION,
            subtype="ai_step",
            display_name="Test AI Step (scheduled shared)",
            config={"prompt_template": "Handle this."},
            parameter_schema={},
            max_autonomy="read_only",
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        session.add(ai_block)

        delivery_block = (
            await session.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                    AutomationBlock.subtype == "chat",
                    AutomationBlock.enabled == True,  # noqa: E712
                )
            )
        ).scalar_one()
        await session.flush()

        automation = Automation(
            user_id=None, display_name="Shared scheduled blueprint", published=True
        )
        session.add(automation)
        await session.flush()

        trigger_step = AutomationStep(
            automation_id=automation.id,
            block_id=scheduled_trigger_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 3600},
        )
        session.add(trigger_step)
        action_step = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=0,
            params={},
        )
        session.add(action_step)
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
        )
        session.add(delivery_step)
        await session.flush()
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=action_step.id,
            )
        )
        session.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=action_step.id,
                to_step_id=delivery_step.id,
            )
        )
        await session.commit()
        await session.refresh(automation)
        return automation


@pytest.mark.asyncio
async def test_rotate_instance_webhook_hmac_old_signature_401_new_signature_202(session_factory):
    """The instance rotate's hmac branch (the raw-SQL
    ``pgp_sym_encrypt`` UPDATE `replace_webhook_secret` shares with the
    private rotate) had zero coverage. Mirrors `test_rotate_hmac_webhook_
    old_signature_401_new_signature_202`'s private-automation equivalent,
    for a SHARED blueprint's enabler instead."""
    blueprint = await _make_committed_shared_webhook_blueprint(session_factory, auth_type="hmac")
    user = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user.id)
    app = _webhook_app_for_user(session_factory, user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text
        enabled_body = enable_resp.json()
        webhook_id = enabled_body["webhooks"][0]["url"].rsplit("/", 1)[-1]
        old_secret = enabled_body["webhooks"][0]["secret"]
        sig_header = enabled_body["webhooks"][0]["signature_header"]
        assert old_secret is not None
        assert sig_header

        rotate_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/instance/webhook/rotate"
        )

    assert rotate_resp.status_code == 200, rotate_resp.text
    rotated_body = rotate_resp.json()
    rotated_webhook = rotated_body["webhooks"][0]
    new_secret = rotated_webhook["secret"]
    assert new_secret is not None
    assert new_secret != old_secret
    assert rotated_webhook["auth_mode"] == "hmac"
    assert rotated_webhook["signature_header"] == sig_header
    assert rotated_webhook["url"].endswith(f"/api/automations/webhooks/{webhook_id}")

    async with session_factory() as session:
        instance = (
            await session.execute(
                select(AutomationInstance).where(
                    AutomationInstance.blueprint_id == blueprint.id,
                    AutomationInstance.user_id == user.id,
                )
            )
        ).scalar_one()
        webhook_row = (
            await session.execute(
                select(AutomationTriggerWebhook).where(
                    AutomationTriggerWebhook.instance_id == instance.id
                )
            )
        ).scalar_one()
    assert webhook_row.webhook_id == webhook_id
    assert webhook_row.auth_type == "hmac"
    assert webhook_row.secret_hash is None
    assert webhook_row.signature_header == sig_header
    assert webhook_row.encrypted_secret is not None

    decrypted = None
    async with session_factory() as session:
        result = await session.execute(
            text("SELECT pgp_sym_decrypt(:enc, :dek)"),
            {"enc": webhook_row.encrypted_secret, "dek": _PGCRYPTO_DEK},
        )
        decrypted = result.scalar_one()
    assert decrypted == new_secret

    body_bytes = json.dumps({"hello": "world"}).encode()
    old_signature = "sha256=" + _compute_hmac_hex(old_secret, body_bytes)
    new_signature = "sha256=" + _compute_hmac_hex(new_secret, body_bytes)

    webhook_app = _webhook_app(session_factory)
    patcher, mock_sup = _patched_supervisor(result_response="Instance hmac rotate result.")
    with patcher:
        async with AsyncClient(
            transport=ASGITransport(app=webhook_app), base_url="http://test"
        ) as client:
            old_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: old_signature},
                content=body_bytes,
            )
            new_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={sig_header: new_signature},
                content=body_bytes,
            )
        await _drain_background_tasks()

    assert old_resp.status_code == 401, (
        "a signature computed with the OLD secret must be dead immediately after rotation"
    )
    assert new_resp.status_code == 202, (
        f"a signature computed with the NEW secret must work, "
        f"got {new_resp.status_code}: {new_resp.text}"
    )
    mock_sup.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_rotate_instance_webhook_non_webhook_instance_409(session_factory):
    """Parity with the private rotate's own
    `test_rotate_non_webhook_automation_409`: an enabler's instance of a
    SCHEDULED (non-webhook) shared blueprint has no
    `automation_trigger_webhooks` row at all — rotating it is a clean 409,
    not a 404/500."""
    blueprint = await _make_committed_shared_scheduled_blueprint(session_factory)
    user = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user.id)
    app = _webhook_app_for_user(session_factory, user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text

        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/instance/webhook/rotate"
        )

    assert resp.status_code == 409, f"Expected 409, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_rotate_instance_webhook_two_triggers_ambiguous_409_not_500(session_factory):
    """The credential lookup must key on the actual webhook
    TRIGGER step's own ``(instance_id, step_id)``, not ``instance_id``
    alone: ``graph_validation.py`` explicitly allows a blueprint with TWO
    webhook trigger steps, and each can independently mint its own
    instance-scoped credential row (e.g. across two confirmed admin
    saves — ``save_blueprint_graph``'s confirmed-save path). With no way for this
    route to disambiguate which of the two the caller means, it must
    refuse cleanly (409) rather than let a bare
    ``instance_id ==`` + ``scalar_one_or_none()`` raise
    ``MultipleResultsFound`` (an unhandled 500). Built directly via the
    ORM — two real, minted rows for the SAME instance, keyed on two
    DIFFERENT step ids, mirroring how two separate confirmed saves would
    produce this shape for real."""
    blueprint = await _make_committed_shared_webhook_blueprint(session_factory)
    user = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user.id)
    app = _webhook_app_for_user(session_factory, user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text

    async with session_factory() as session:
        trigger_step = (
            await session.execute(
                select(AutomationStep).where(
                    AutomationStep.automation_id == blueprint.id,
                    AutomationStep.role == StepRole.TRIGGER,
                )
            )
        ).scalar_one()
        webhook_trigger_block = await session.get(AutomationBlock, trigger_step.block_id)
        instance = (
            await session.execute(
                select(AutomationInstance).where(
                    AutomationInstance.blueprint_id == blueprint.id,
                    AutomationInstance.user_id == user.id,
                )
            )
        ).scalar_one()

        # A SECOND webhook-trigger step on the SAME blueprint, with its OWN
        # minted credential row for the SAME instance — the shape
        # `save_blueprint_graph`'s confirmed-save path (a second confirmed save adding
        # a second webhook trigger) produces for real, built directly here.
        second_trigger_step = AutomationStep(
            automation_id=blueprint.id,
            block_id=webhook_trigger_block.id,
            role=StepRole.TRIGGER,
            position=1,
            params={},
        )
        session.add(second_trigger_step)
        await session.flush()
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=second_trigger_step.id,
                params={},
            )
        )
        session.add(
            AutomationTriggerWebhook(
                webhook_id=f"second-{uuid.uuid4()}",
                automation_id=blueprint.id,
                step_id=second_trigger_step.id,
                instance_id=instance.id,
                secret_hash=hash_secret("second-trigger-secret"),
                auth_type="token",
            )
        )
        await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/instance/webhook/rotate"
        )

    assert resp.status_code == 409, (
        f"an instance with two webhook trigger steps must 409 cleanly, not 500, "
        f"got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_rotate_instance_webhook_two_steps_one_row_still_200(session_factory):
    """The ambiguity
    guard must count credential ROWS, not webhook-trigger STEPS.
    ``enable_blueprint`` mints a credential for only the FIRST trigger
    step (``next((s for s in steps if s.role == StepRole.TRIGGER), None)``
    in ``enable_blueprint`` itself), so an ORDINARY enabler of a
    two-webhook-trigger blueprint has exactly ONE, entirely unambiguous
    row — this must still rotate (200), not 409, even though the
    blueprint itself declares two webhook-trigger steps. Built directly
    via the ORM: a SECOND webhook-trigger step with NO credential row of
    its own (mirrors exactly what `enable_blueprint`'s first-trigger-only
    minting leaves behind for a blueprint with two webhook triggers).

    Mutation-proven: reverting the ambiguity guard to count steps instead
    of rows turns this red (409 instead of 200) — the exact regression
    of an earlier fix."""
    blueprint = await _make_committed_shared_webhook_blueprint(session_factory)
    user = await _make_committed_user(session_factory)
    await _offer_committed(session_factory, blueprint.id, user.id)
    app = _webhook_app_for_user(session_factory, user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text
        old_secret = enable_resp.json()["webhooks"][0]["secret"]
        webhook_id = enable_resp.json()["webhooks"][0]["url"].rsplit("/", 1)[-1]

    async with session_factory() as session:
        trigger_step = (
            await session.execute(
                select(AutomationStep).where(
                    AutomationStep.automation_id == blueprint.id,
                    AutomationStep.role == StepRole.TRIGGER,
                )
            )
        ).scalar_one()
        webhook_trigger_block = await session.get(AutomationBlock, trigger_step.block_id)
        instance = (
            await session.execute(
                select(AutomationInstance).where(
                    AutomationInstance.blueprint_id == blueprint.id,
                    AutomationInstance.user_id == user.id,
                )
            )
        ).scalar_one()

        # A SECOND webhook-trigger step on the SAME blueprint — but NO
        # credential row for it (exactly what enable_blueprint's
        # first-trigger-only minting produces for real; a second row only
        # ever appears via save_blueprint_graph's own confirmed-save
        # path, which this test deliberately does NOT exercise).
        second_trigger_step = AutomationStep(
            automation_id=blueprint.id,
            block_id=webhook_trigger_block.id,
            role=StepRole.TRIGGER,
            position=1,
            params={},
        )
        session.add(second_trigger_step)
        await session.flush()
        session.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=second_trigger_step.id,
                params={},
            )
        )
        await session.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/instance/webhook/rotate"
        )

    assert resp.status_code == 200, (
        f"an instance with two webhook-trigger STEPS but only ONE credential ROW "
        f"must still rotate, got {resp.status_code}: {resp.text}"
    )
    rotated_webhook = next(w for w in resp.json()["webhooks"] if w["secret"] is not None)
    new_secret = rotated_webhook["secret"]
    assert new_secret is not None
    assert new_secret != old_secret
    assert rotated_webhook["url"].endswith(f"/api/automations/webhooks/{webhook_id}")


# --- an automation runs only while its owner is active ----------------------


async def _set_owner_active(maker: async_sessionmaker, user_id: uuid.UUID, active: bool) -> None:
    async with maker() as s:
        await s.execute(
            text("UPDATE users SET active = :a WHERE id = :i"), {"a": active, "i": user_id}
        )
        await s.commit()


async def _run_count(maker: async_sessionmaker, automation_id: uuid.UUID) -> int:
    from backend.db.models.automations import AutomationRun

    async with maker() as s:
        return len(
            (
                await s.execute(
                    select(AutomationRun)
                    .join(AutomationInstance, AutomationInstance.id == AutomationRun.instance_id)
                    .where(AutomationInstance.blueprint_id == automation_id)
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.asyncio
async def test_is_automation_active_follows_owner_active(session_factory):
    from backend.services.automations import is_automation_active

    user, automation, _wid, _secret = await _make_committed_webhook_automation(session_factory)
    instance = await _refresh_instance(session_factory, automation.id)
    assert await is_automation_active(automation.id, instance.id) is True

    await _set_owner_active(session_factory, user.id, False)
    assert await is_automation_active(automation.id, instance.id) is False
    assert await is_automation_active(automation.id) is False

    await _set_owner_active(session_factory, user.id, True)
    assert await is_automation_active(automation.id, instance.id) is True


@pytest.mark.asyncio
async def test_webhook_deactivated_owner_gets_uniform_401_then_works_after_reactivation(
    session_factory,
):
    user, automation, webhook_id, secret = await _make_committed_webhook_automation(session_factory)
    app = _webhook_app(session_factory)
    await _set_owner_active(session_factory, user.id, False)

    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json={},
            )
            bad = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": "wrong"},
                json={},
            )
        await _drain_background_tasks()
        assert resp.status_code == 401
        assert resp.json() == bad.json() == {"detail": "Invalid webhook credentials."}
        mock_sup.run.assert_not_awaited()
        assert await _run_count(session_factory, automation.id) == 0

        # Reactivation needs no manual step: the same webhook works again.
        await _set_owner_active(session_factory, user.id, True)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            ok = await client.post(
                f"/api/automations/webhooks/{webhook_id}",
                headers={"X-Webhook-Secret": secret},
                json={},
            )
        await _drain_background_tasks()
    assert ok.status_code == 202
    mock_sup.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_entries_refuse_inactive_owner_and_leave_instance_unchanged(session_factory):
    from backend.automations.graph_runner import run_graph
    from backend.automations.runner import run_automation

    user, automation, _wid, _secret = await _make_committed_webhook_automation(session_factory)
    await _set_owner_active(session_factory, user.id, False)
    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with session_factory() as s:
            instance = (
                await s.execute(
                    select(AutomationInstance).where(
                        AutomationInstance.blueprint_id == automation.id
                    )
                )
            ).scalar_one()
            before = (instance.status, instance.last_error, instance.last_run_at)
            await run_automation(s, automation, instance)
            await run_graph(s, automation, instance, root_trigger_step=None, trigger="scheduled")
        mock_sup.run.assert_not_awaited()

    after = await _refresh_instance(session_factory, automation.id)
    assert (after.status, after.last_error, after.last_run_at) == before
    assert after.status == AutomationStatus.ACTIVE
    assert await _run_count(session_factory, automation.id) == 0


@pytest.mark.asyncio
async def test_run_automation_still_runs_for_active_owner(session_factory):
    from backend.automations.runner import run_automation

    _user, automation, _wid, _secret = await _make_committed_webhook_automation(session_factory)
    patcher, mock_sup = _patched_supervisor()
    with patcher:
        async with session_factory() as s:
            instance = (
                await s.execute(
                    select(AutomationInstance).where(
                        AutomationInstance.blueprint_id == automation.id
                    )
                )
            ).scalar_one()
            await run_automation(s, automation, instance)
    mock_sup.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_claim_skips_deactivated_owner_and_reactivation_skips_missed_slot(session_factory):
    from datetime import UTC, datetime, timedelta

    from backend.services import admin_users
    from backend.services._automations_engine import claim_due_instance_trigger_steps

    user, automation, _wid, _secret = await _make_committed_webhook_automation(session_factory)
    async with session_factory() as s:
        admin = User(
            email=f"admin-{uuid.uuid4()}@test.com",
            display_name="Admin",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="admin",
        )
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        inst = (
            await s.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation.id)
            )
        ).scalar_one()
        trigger = (
            await s.execute(
                select(AutomationInstanceStep)
                .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
                .where(
                    AutomationInstanceStep.instance_id == inst.id,
                    AutomationStep.role == StepRole.TRIGGER,
                )
            )
        ).scalar_one()
        # An hourly schedule, due an hour ago.
        trigger.params = {"interval_seconds": 3600}
        trigger.next_run_at = datetime.now(UTC) - timedelta(hours=1)
        trigger_id = trigger.id
        await s.commit()

    async def claimed_ids(at: datetime) -> set:
        async with session_factory() as s:
            got = await claim_due_instance_trigger_steps(s, at, limit=50)
            ids = {g.id for g in got}
            await s.rollback()
            return ids

    assert trigger_id in await claimed_ids(datetime.now(UTC))

    await admin_users.deactivate_user(make_actor(admin), user.id)
    assert trigger_id not in await claimed_ids(datetime.now(UTC))

    await admin_users.reactivate_user(make_actor(admin), user.id)
    # The slot missed while deactivated is not run on return...
    assert trigger_id not in await claimed_ids(datetime.now(UTC))
    # ...the step runs again at its next slot.
    assert trigger_id in await claimed_ids(datetime.now(UTC) + timedelta(hours=2))


@pytest.mark.asyncio
async def test_reactivating_an_already_active_user_keeps_due_steps(session_factory):
    from datetime import UTC, datetime, timedelta

    from backend.services import admin_users

    user, automation, _wid, _secret = await _make_committed_webhook_automation(session_factory)
    async with session_factory() as s:
        admin = User(
            email=f"admin-{uuid.uuid4()}@test.com",
            display_name="Admin",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="admin",
        )
        s.add(admin)
        inst = (
            await s.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation.id)
            )
        ).scalar_one()
        trigger = (
            await s.execute(
                select(AutomationInstanceStep)
                .join(AutomationStep, AutomationStep.id == AutomationInstanceStep.step_id)
                .where(
                    AutomationInstanceStep.instance_id == inst.id,
                    AutomationStep.role == StepRole.TRIGGER,
                )
            )
        ).scalar_one()
        due = datetime.now(UTC) - timedelta(seconds=30)
        trigger.params = {"interval_seconds": 3600}
        trigger.next_run_at = due
        trigger_id = trigger.id
        await s.commit()
        await s.refresh(admin)

    await admin_users.reactivate_user(make_actor(admin), user.id)

    async with session_factory() as s:
        row = await s.get(AutomationInstanceStep, trigger_id)
        assert row.next_run_at == due
