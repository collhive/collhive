"""Integration tests for outbound delivery/webhook authoring via the
whole-graph save.

Mirrors ``test_automation_graph_save.py``'s inbound webhook-trigger
mint-via-graph-save coverage, flipped for the OUTBOUND delivery side —
symmetric to how ``test_automation_delivery_webhooks.py`` (compose-time
mint) mirrors ``test_automation_webhooks.py`` (compose-time inbound mint).

Covers:
  - A graph save that ADDS a NEW delivery/webhook step (carrying
    ``delivery_webhook.target_url``) mints the sidecar and returns the
    one-time secret, exactly like ``create_automation`` does.
  - The mint is step-keyed (``automation_delivery_webhooks.step_id`` points
    at the NEW step).
  - A missing/SSRF-rejected target URL is a field-addressable 422
    (``invalid_delivery_target_url``), step-pinned — retiring the prior
    ``unsupported_new_delivery_webhook_step`` restriction (asserted absent).
  - Two NEW delivery/webhook steps in one save 422
    (``too_many_new_delivery_webhooks``) — neither is minted. This cap is
    UNCHANGED — its sibling cap on the
    INBOUND side (``too_many_new_webhook_triggers``, the one this
    docstring used to call symmetric) was retired there: a save may now
    mint any number of new webhook-TRIGGER sidecars in one save (see
    ``test_automation_graph_save.py``'s own multi-trigger coverage), but
    the outbound delivery-webhook side still caps at one per save.
  - An EXISTING delivery/webhook step resaved (with or without the
    ``delivery_webhook`` field) keeps its sidecar untouched (identity
    preservation).

DNS resolution (the SSRF guard's ``socket.getaddrinfo`` call) is mocked via
a stand-in for the ``socket`` name as imported into
``backend/automations/delivery_webhook.py`` (patch-where-imported, per
docs/claude-roles/CLAUDE-CODER.md) — same fixture shape as ``test_automation_delivery_webhooks.py``.
"""

from __future__ import annotations

import asyncio
import os
import socket as real_socket
import types
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.automations.delivery_webhook as delivery_webhook_mod
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    StepRole,
)
from backend.db.models.automations import AutomationBlock, AutomationDeliveryWebhook
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.main import create_app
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
def seeded_tenant_config(_clean_slate):
    """A public_url is required for webhook-url building — mirrors
    test_automation_graph_save.py."""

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
    ``_mock_dns_to_private_ip`` when they need to exercise rejection.
    Patches delivery_webhook.py's ``socket`` name (patch-where-imported)."""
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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
    app.state.owner_id = user.id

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


async def _create_linear_automation(client: AsyncClient, db: AsyncSession) -> dict:
    """POST a simple trigger(scheduled) -> action -> delivery(chat)
    automation via the real create endpoint, return its response JSON."""
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    delivery_block = await _get_seeded_block(AutomationBlockKind.DELIVERY, "chat")
    resp = await client.post(
        "/api/automations",
        json={
            "display_name": "Test automation",
            "persona_id": str(
                await own_automation_persona_id(db, client._transport.app.state.owner_id)
            ),
            "trigger_block_id": str(trigger_block.id),
            "action_block_id": str(ai_block.id),
            "action_params": {"focus": "Summarise."},
            "schedule": {"interval_seconds": 3600},
            "delivery_block_id": str(delivery_block.id),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _get(client: AsyncClient, automation_id: str) -> dict:
    resp = await client.get(f"/api/automations/{automation_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _graph_payload_from_response(data: dict) -> dict:
    return {
        "steps": [
            {
                "id": s["id"],
                "block_id": s["block_id"],
                "role": s["role"],
                "position": s["position"],
                "params": s["params"],
                "output_key": s["output_key"],
                "container_step_id": s["container_step_id"],
            }
            for s in data["steps"]
        ],
        "edges": [
            {
                "from_step_id": e["from_step_id"],
                "to_step_id": e["to_step_id"],
                "outcome_key": e["outcome_key"],
            }
            for e in data["edges"]
        ],
        "paths": [
            {
                "id": p["id"],
                "condition_step_id": p["condition_step_id"],
                "outcome_key": p["outcome_key"],
                "name": p["name"],
                "color": p["color"],
                "when": p["when"],
            }
            for p in data["paths"]
        ],
        "version": data["updated_at"],
    }


# ===========================================================================
# Mint on graph save (new step)
# ===========================================================================


@pytest.mark.asyncio
async def test_new_delivery_webhook_step_mints_and_returns_secret_once_step_keyed(
    db, webhook_delivery_block_id
):
    user = await _make_user(db)
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        new_delivery_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": new_delivery_id,
                "block_id": str(webhook_delivery_block_id),
                "role": "delivery",
                "position": 2,
                "params": {},
                "output_key": None,
                "container_step_id": None,
                "delivery_webhook": {"target_url": "https://example.com/hook"},
            }
        )
        payload["edges"].append(
            {"from_step_id": action["id"], "to_step_id": new_delivery_id, "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["delivery_webhook_secret"]
        assert data["delivery_webhook_auth_type"] == "token"
        assert data["delivery_webhook_signature_header"] is None

        # A subsequent GET never re-reveals the secret.
        again = await _get(client, detail["id"])
        assert again["delivery_webhook_secret"] is None

    row = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == uuid.UUID(detail["id"])
            )
        )
    ).scalar_one()
    assert str(row.step_id) == new_delivery_id
    assert row.target_url == "https://example.com/hook"

    decrypted = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(:enc, :dek)"),
            {"enc": row.encrypted_secret, "dek": _PGCRYPTO_DEK},
        )
    ).scalar_one()
    assert decrypted == data["delivery_webhook_secret"]


@pytest.mark.asyncio
async def test_new_delivery_webhook_step_missing_target_url_returns_422_and_retires_old_code(
    db, webhook_delivery_block_id
):
    """Also asserts the retired unsupported_new_delivery_webhook_step code
    is gone — this is the exact shape that used to trip it (a NEW
    delivery/webhook step, no target URL field to mint from)."""
    user = await _make_user(db)
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        new_delivery_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": new_delivery_id,
                "block_id": str(webhook_delivery_block_id),
                "role": "delivery",
                "position": 2,
                "params": {},
                "output_key": None,
                "container_step_id": None,
                # No delivery_webhook field at all.
            }
        )
        payload["edges"].append(
            {"from_step_id": action["id"], "to_step_id": new_delivery_id, "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    issues = resp.json()["detail"]
    codes = {i["code"] for i in issues}
    assert "invalid_delivery_target_url" in codes
    assert "unsupported_new_delivery_webhook_step" not in codes
    pinned = next(i for i in issues if i["code"] == "invalid_delivery_target_url")
    assert pinned["step_id"] == new_delivery_id

    # Nothing was minted — the save wrote nothing (422 = no writes).
    row = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == uuid.UUID(detail["id"])
            )
        )
    ).scalar_one_or_none()
    assert row is None


@pytest.mark.asyncio
async def test_new_delivery_webhook_step_ssrf_rejected_target_returns_422(
    db, webhook_delivery_block_id, monkeypatch
):
    _mock_dns_to_private_ip(monkeypatch)
    user = await _make_user(db)
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        new_delivery_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": new_delivery_id,
                "block_id": str(webhook_delivery_block_id),
                "role": "delivery",
                "position": 2,
                "params": {},
                "output_key": None,
                "container_step_id": None,
                "delivery_webhook": {"target_url": "https://internal.example.com/hook"},
            }
        )
        payload["edges"].append(
            {"from_step_id": action["id"], "to_step_id": new_delivery_id, "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    issues = resp.json()["detail"]
    codes = {i["code"] for i in issues}
    assert "invalid_delivery_target_url" in codes
    pinned = next(i for i in issues if i["code"] == "invalid_delivery_target_url")
    assert pinned["step_id"] == new_delivery_id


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
async def test_new_delivery_webhook_step_malformed_target_returns_422_not_500(
    db, webhook_delivery_block_id, bad_url
):
    """Graph-save side: a MALFORMED
    (not merely SSRF-rejected) target_url previously escaped as a raw 500
    here too — the SAME ``validate_delivery_url`` guard is shared with the
    compose path (test_automation_delivery_webhooks.py's mirror test).
    Must be a clean 422 (``invalid_delivery_target_url``), and nothing is
    minted."""
    user = await _make_user(db)
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        new_delivery_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": new_delivery_id,
                "block_id": str(webhook_delivery_block_id),
                "role": "delivery",
                "position": 2,
                "params": {},
                "output_key": None,
                "container_step_id": None,
                "delivery_webhook": {"target_url": bad_url},
            }
        )
        payload["edges"].append(
            {"from_step_id": action["id"], "to_step_id": new_delivery_id, "outcome_key": None}
        )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    issues = resp.json()["detail"]
    codes = {i["code"] for i in issues}
    assert "invalid_delivery_target_url" in codes

    row = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == uuid.UUID(detail["id"])
            )
        )
    ).scalar_one_or_none()
    assert row is None


@pytest.mark.asyncio
async def test_graph_save_ownership_check_still_precedes_ssrf_prevalidation(
    db, webhook_delivery_block_id, monkeypatch
):
    """The SSRF pre-validation pass was
    hoisted to run BEFORE the row lock, but ownership is still checked
    FIRST (an unlocked ``load_automation_owned_by`` read — now in
    ``backend/services/_automations_shared.py`` — precedes it) — a
    save against ANOTHER user's automation must still 404, never leak past
    that into a 422/400 from URL validation, even when the payload carries
    an SSRF-rejected target_url. DNS is mocked to a private IP so a
    regression that skipped the ownership check would be caught as a 422,
    not accidentally pass for an unrelated reason."""
    _mock_dns_to_private_ip(monkeypatch)
    owner = await _make_user(db)
    intruder = await _make_user(db)

    owner_app = _make_app(owner)
    async with AsyncClient(
        transport=ASGITransport(app=owner_app), base_url="http://test"
    ) as owner_client:
        detail = await _create_linear_automation(owner_client, db)

    intruder_app = _make_app(intruder)
    async with AsyncClient(
        transport=ASGITransport(app=intruder_app), base_url="http://test"
    ) as intruder_client:
        payload = _graph_payload_from_response(detail)
        action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        new_delivery_id = str(uuid.uuid4())
        payload["steps"].append(
            {
                "id": new_delivery_id,
                "block_id": str(webhook_delivery_block_id),
                "role": "delivery",
                "position": 2,
                "params": {},
                "output_key": None,
                "container_step_id": None,
                "delivery_webhook": {"target_url": "https://internal.example.com/hook"},
            }
        )
        payload["edges"].append(
            {"from_step_id": action["id"], "to_step_id": new_delivery_id, "outcome_key": None}
        )
        resp = await intruder_client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_too_many_new_delivery_webhooks_returns_422(db, webhook_delivery_block_id):
    user = await _make_user(db)
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = await _create_linear_automation(client, db)
        payload = _graph_payload_from_response(detail)
        action = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        for _ in range(2):
            new_id = str(uuid.uuid4())
            payload["steps"].append(
                {
                    "id": new_id,
                    "block_id": str(webhook_delivery_block_id),
                    "role": "delivery",
                    "position": 2,
                    "params": {},
                    "output_key": None,
                    "container_step_id": None,
                    "delivery_webhook": {"target_url": "https://example.com/hook"},
                }
            )
            payload["edges"].append(
                {"from_step_id": action["id"], "to_step_id": new_id, "outcome_key": None}
            )
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)

    assert resp.status_code == 422, resp.text
    codes = {i["code"] for i in resp.json()["detail"]}
    assert "too_many_new_delivery_webhooks" in codes

    row = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == uuid.UUID(detail["id"])
            )
        )
    ).scalar_one_or_none()
    assert row is None


# ===========================================================================
# Identity preservation — an EXISTING delivery/webhook step is untouched
# ===========================================================================


@pytest.mark.asyncio
async def test_resave_existing_delivery_webhook_step_preserves_sidecar(
    db, webhook_delivery_block_id
):
    user = await _make_user(db)
    trigger_block = await _get_seeded_block(AutomationBlockKind.TRIGGER, "scheduled")
    ai_block = await _get_seeded_block(AutomationBlockKind.ACTION, "ai_step")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_resp = await client.post(
            "/api/automations",
            json={
                "display_name": "Webhook delivery automation",
                "persona_id": str(
                    await own_automation_persona_id(db, client._transport.app.state.owner_id)
                ),
                "trigger_block_id": str(trigger_block.id),
                "action_block_id": str(ai_block.id),
                "action_params": {"prompt_template": "hi"},
                "schedule": {"interval_seconds": 3600},
                "delivery_block_id": str(webhook_delivery_block_id),
                "delivery_target_url": "https://example.com/hook",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        detail = create_resp.json()
        original_secret = detail["delivery_webhook_secret"]
        assert original_secret

        row_before = (
            await db.execute(
                select(AutomationDeliveryWebhook).where(
                    AutomationDeliveryWebhook.automation_id == uuid.UUID(detail["id"])
                )
            )
        ).scalar_one()
        secret_hash_before = row_before.encrypted_secret
        step_id_before = row_before.step_id
        target_url_before = row_before.target_url

        # Resave — edit something unrelated (the action step's params). No
        # `delivery_webhook` field is sent on the (existing) delivery step.
        payload = _graph_payload_from_response(detail)
        action_step = next(s for s in payload["steps"] if s["role"] == StepRole.ACTION)
        action_step["params"] = {"prompt_template": "hi, updated"}
        resp = await client.put(f"/api/automations/{detail['id']}/graph", json=payload)
        assert resp.status_code == 200, resp.text
        after = resp.json()

    # The save did not mint a new sidecar (no NEW delivery/webhook step) —
    # no secret is echoed on this response.
    assert after["delivery_webhook_secret"] is None

    row_after = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.automation_id == uuid.UUID(detail["id"])
            )
        )
    ).scalar_one()
    assert row_after.id == row_before.id
    assert row_after.encrypted_secret == secret_hash_before
    assert row_after.step_id == step_id_before
    assert row_after.target_url == target_url_before
