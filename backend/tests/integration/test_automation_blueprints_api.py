"""Integration tests for the published-blueprint user surface
(instance-scoped surface included):

  GET    /api/automations/blueprints                  — list published admin
                                                          blueprints, each
                                                          flagged
                                                          enabled_for_me/
                                                          enableable
  POST   /api/automations/blueprints/{id}/enable       — create the caller's
                                                          own AutomationInstance
  DELETE /api/automations/blueprints/{id}/enable       — SOFT disable (sets
                                                          the caller's own
                                                          instance
                                                          enabled=False;
                                                          history kept)
  PATCH  /api/automations/blueprints/{id}/instance     — partial update of
                                                          the caller's own
                                                          instance
  DELETE /api/automations/blueprints/{id}/instance     — HARD delete the
                                                          caller's own
                                                          instance (CASCADEs)
  POST   /api/automations/blueprints/{id}/instance/run — manual run of the
                                                          caller's own
                                                          instance
  POST   /api/automations/blueprints/{id}/instance/resume — resume the
                                                          caller's own
                                                          instance from
                                                          status='error'

There is no admin blueprint-authoring surface yet — every test here
mints a ``user_id IS NULL, published=True`` ``Automation`` row directly via
the ORM, exactly as ``backend/services/automation_blueprints.py``'s own
module docstring says a test in this position should.

Real service + real router, ``httpx.ASGITransport`` — mirrors
``test_automations_api.py``'s fixtures verbatim (seeded blocks, seeded
tenant config, a rolled-back transactional ``db`` fixture, ``_make_app``
overriding ``get_current_user`` — which is the same underlying callable
``get_current_user_dual`` re-exports, so overriding it here covers both).
"""

from __future__ import annotations

import os
import socket as real_socket
import types
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.automations.delivery_webhook as delivery_webhook_mod
from backend.auth.jwt import get_current_user
from backend.automations.graph_runner import effective_step_params
from backend.constants import DEFAULT_PGCRYPTO_KEY, ENV_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationRunStatus,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationDeliveryWebhook,
    AutomationEdge,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationRun,
    AutomationStep,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaAutomation, PersonaSkill
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services._automations_shared import compute_next_run_at
from backend.services.automation_blueprints import NOT_OFFERED_ENABLE_MESSAGE
from backend.tests.fixtures.persona_access import (
    connect,
    offer_blueprint,
    offer_skill,
    set_persona_models,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_PGCRYPTO_DEK = os.environ.get(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    import asyncio
    from unittest.mock import patch

    from backend.db.seed import seed_automation_blocks

    test_factory = async_sessionmaker(create_async_engine(ASYNC_URL), expire_on_commit=False)
    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


@pytest.fixture(scope="module", autouse=True)
def seeded_tenant_config(_clean_slate):
    """A public_url is required for automations-router startup paths in
    this file's app instances (mirrors test_automations_api.py)."""
    import asyncio

    from backend.db.models.tenant import TenantConfig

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


@pytest_asyncio.fixture
async def session_factory():
    """A fresh-engine sessionmaker for COMMITTED reads/writes — used only
    by the O(1)-statements test below, which needs
    real committed rows visible to a second, independent connection (the
    statement-counting helper's own ``engine.connect()``)."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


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

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


async def _get_seeded_delivery_block(db: AsyncSession) -> AutomationBlock:
    result = await db.execute(
        select(AutomationBlock).where(
            AutomationBlock.kind == AutomationBlockKind.DELIVERY,
            AutomationBlock.subtype == "chat",
            AutomationBlock.enabled == True,  # noqa: E712
        )
    )
    return result.scalars().first()


async def _get_seeded_trigger_block(db: AsyncSession) -> AutomationBlock:
    """The REAL seeded 'scheduled' trigger block (``backend/db/seed.py``)
    — unlike this file's own test FIXTURE trigger block (built inline by
    ``_make_published_blueprint``), its ``parameter_schema`` declares NO
    ``required`` list at all. The cross-key
    schedule-overlay tests need THIS block — a fixture requiring
    ``interval_seconds`` unconditionally can never reach a ``daily_at``
    -only override without a spurious 400 first."""
    result = await db.execute(
        select(AutomationBlock).where(
            AutomationBlock.kind == AutomationBlockKind.TRIGGER,
            AutomationBlock.subtype == "scheduled",
            AutomationBlock.enabled == True,  # noqa: E712
        )
    )
    block = result.scalar_one_or_none()
    assert block is not None, "seeded_blocks fixture must run first"
    return block


async def _make_published_blueprint(
    db: AsyncSession,
    *,
    display_name: str = "Test blueprint",
    published: bool = True,
    action_block: AutomationBlock | None = None,
    action_params: dict | None = None,
    delivery_block: AutomationBlock | None = None,
    trigger_block: AutomationBlock | None = None,
    trigger_params: dict | None = None,
    offered_to: tuple[User, ...] | list[User] = (),
    offered_by: Persona | None = None,
) -> tuple[Automation, AutomationStep, AutomationStep, AutomationStep]:
    """Mint a ``user_id IS NULL`` blueprint (published unless told
    otherwise) wired trigger(scheduled) -> action -> delivery, edges
    included. There is no admin authoring surface yet — this is the
    direct-ORM path ``automation_blueprints.py``'s own docstring says a
    test in this position takes.

    ``delivery_block`` defaults to the seeded 'chat' delivery block; pass a
    ``delivery/webhook`` block to build a
    webhook-DELIVERING blueprint instead.

    ``trigger_block`` defaults to a fresh test FIXTURE 'scheduled' trigger
    block whose ``parameter_schema`` REQUIRES ``interval_seconds`` — pass
    the REAL SEEDED 'scheduled' block (``get_seeded_trigger_block``, no
    ``required`` list at all) for any test of the cross-key schedule
    overlay: a fixture block that hard-requires
    ``interval_seconds`` cannot reach a ``daily_at``-only override without
    tripping the (unrelated) required-param 400 first, which is exactly
    why this class of bug is invisible to tests that use that fixture.
    ``trigger_params`` overrides the trigger step's own default
    params (``{"interval_seconds": 3600}`` unless given).

    ``offered_to``: users connected to a fresh persona that
    offers the blueprint — without one, a user neither sees nor may enable
    it, and an instance of it is refused at run time. ``offered_by``: offer
    it through that persona instead of a fresh one — the persona every step
    runs as, so it must offer a pinned skill.
    """
    if delivery_block is None:
        delivery_block = await _get_seeded_delivery_block(db)
    assert delivery_block is not None, "seeded_blocks fixture must run first"

    if trigger_block is None:
        trigger_block = AutomationBlock(
            kind=AutomationBlockKind.TRIGGER,
            subtype="scheduled",
            display_name="Scheduled",
            config={},
            parameter_schema={"required": ["interval_seconds"]},
            enabled=True,
        )
        db.add(trigger_block)

    if action_block is None:
        action_block = AutomationBlock(
            kind=AutomationBlockKind.ACTION,
            subtype="ai_step",
            display_name="Draft",
            config={"prompt_template": "Do the thing"},
            parameter_schema={},
            max_autonomy="read_only",
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        db.add(action_block)
    await db.flush()

    automation = Automation(
        user_id=None,
        display_name=display_name,
        published=published,
    )
    db.add(automation)
    await db.flush()

    trigger_step = AutomationStep(
        automation_id=automation.id,
        block_id=trigger_block.id,
        role=StepRole.TRIGGER,
        position=0,
        params=trigger_params if trigger_params is not None else {"interval_seconds": 3600},
    )
    db.add(trigger_step)
    action_step = AutomationStep(
        automation_id=automation.id,
        block_id=action_block.id,
        role=StepRole.ACTION,
        position=0,
        params=action_params or {},
    )
    db.add(action_step)
    delivery_step = AutomationStep(
        automation_id=automation.id,
        block_id=delivery_block.id,
        role=StepRole.DELIVERY,
        position=1,
        params={},
    )
    db.add(delivery_step)
    await db.flush()

    db.add(
        AutomationEdge(
            automation_id=automation.id, from_step_id=trigger_step.id, to_step_id=action_step.id
        )
    )
    db.add(
        AutomationEdge(
            automation_id=automation.id, from_step_id=action_step.id, to_step_id=delivery_step.id
        )
    )
    await db.flush()
    if offered_to:
        await offer_blueprint(
            db,
            automation.id,
            *(u.id for u in offered_to),
            persona_id=offered_by.id if offered_by is not None else None,
        )
    return automation, trigger_step, action_step, delivery_step


async def _make_group_and_skill(db: AsyncSession) -> tuple[Persona, Skill]:
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": provider.id, "api_key": "test-api-key", "key": _PGCRYPTO_DEK},
    )
    model = LlmModel(
        provider_id=provider.id, model_identifier="test-model", display_name="Test Model"
    )
    db.add(model)
    await db.flush()

    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    skill = Skill(
        name=f"secret-skill-{uuid.uuid4()}",
        display_name="Secret Skill",
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="do_thing"))
    await db.flush()
    # A persona named so a refusal that names it is recognisable (issue
    # the enable refusal names the PERSONA that offers the skill),
    # offering the skill — nobody is connected to it yet. Returned in the
    # legacy "group" slot (skill groups are gone).
    persona = Persona(name=f"Finance {uuid.uuid4().hex[:8]}")
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model.id)
    await offer_skill(db, persona.id, skill.id)
    return persona, skill


async def _grant_group(db: AsyncSession, user: User, persona: Persona) -> None:
    """The equivalent of a legacy group GRANT:
    connect *user* to the persona offering the skill."""
    await connect(db, user.id, persona.id)


async def _make_private_automation_with_instance(db: AsyncSession, user_id) -> Automation:
    """A PRIVATE automation (``user_id`` NOT NULL) with its own instance —
    exactly the 1:1 blueprint:instance shape ``POST /api/automations``
    produces — built directly via the ORM rather than by driving the real
    create route (which needs a seeded ai_step block this file's
    blueprint-focused tests don't otherwise seed). Used ONLY by the
    ownership regression tests below: a caller's OWN private
    automation must 404 on every ``.../instance`` route, never be treated
    as a valid target there."""
    automation = Automation(user_id=user_id, display_name="My private automation")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user_id,
        enabled=True,
        status=AutomationStatus.ACTIVE,
    )
    db.add(instance)
    await db.flush()
    return automation


async def _make_webhook_delivery_block(
    db: AsyncSession, *, auth_type: str = "token"
) -> AutomationBlock:
    """A ``delivery/webhook`` block — mirrors
    ``test_automation_delivery_webhooks.py``'s module-level fixture, but
    minted per-test here since this file's blueprints are built directly
    per-test rather than off a shared module fixture."""
    block = AutomationBlock(
        kind=AutomationBlockKind.DELIVERY,
        subtype=AutomationBlockSubtype.WEBHOOK,
        display_name="Outbound Webhook",
        config={"auth_type": auth_type},
        parameter_schema={},
        enabled=True,
    )
    db.add(block)
    await db.flush()
    return block


@pytest.fixture(autouse=True)
def _mock_dns_to_public_ip(monkeypatch):
    """By default, every hostname the SSRF guard resolves in these tests
    maps to a public IP — mirrors ``test_automation_delivery_webhooks.py``'s
    identical fixture. Individual delivery-webhook tests override with
    ``_mock_dns_to_private_ip`` to exercise the SSRF rejection path.
    Patches ``delivery_webhook.py``'s ``socket`` name (patch-where-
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


# ---------------------------------------------------------------------------
# GET /api/automations/blueprints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_blueprints_empty(db):
    user = await _make_user(db)
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blueprints")
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_list_blueprints_excludes_unpublished_and_private(db):
    user = await _make_user(db)
    await _make_published_blueprint(
        db, offered_to=[user], display_name="Draft blueprint", published=False
    )
    other_owner = await _make_user(db)
    private = Automation(user_id=other_owner.id, display_name="Someone's private automation")
    db.add(private)
    await db.flush()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blueprints")
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_list_blueprints_shows_enabled_for_me(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], display_name="Weekly digest"
    )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        before = await client.get("/api/automations/blueprints")
        assert before.status_code == 200
        [row] = before.json()
        assert row["id"] == str(blueprint.id)
        assert row["enabled_for_me"] is False
        assert row["instance_id"] is None

        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text

        after = await client.get("/api/automations/blueprints")
        [row_after] = after.json()
        assert row_after["enabled_for_me"] is True
        assert row_after["instance_id"] == enable_resp.json()["instance_id"]


@pytest.mark.asyncio
async def test_unpublish_with_live_instance_stays_listed_claimable_not_enableable(
    session_factory,
):
    """Decided: unpublishing a
    blueprint that has a live instance must NOT orphan that instance:
    (1) the enabler's own ``GET /api/automations/blueprints`` still lists
    the row, now with ``published: false`` and ``enableable: false`` (so
    the UI can render "no longer offered"); (2) the scheduler's own claim
    query (``claim_due_instance_trigger_steps``) still picks up the
    instance's trigger step exactly as if nothing changed; (3) a SECOND,
    not-yet-enabled user gets 404 attempting to enable the now-unpublished
    blueprint, same as any other unpublished blueprint."""
    from backend.services._automations_engine import claim_due_instance_trigger_steps
    from backend.services.automation_blueprints_admin import unpublish_blueprint

    async with session_factory() as s:
        enabler = await _make_user(s)
        newcomer = await _make_user(s)
        blueprint, trigger_step, action_step, _delivery_step = await _make_published_blueprint(
            s, offered_to=[enabler, newcomer], display_name="Digest"
        )
        await s.commit()
        await s.refresh(enabler)
        await s.refresh(newcomer)
        await s.refresh(blueprint)
        await s.refresh(trigger_step)
        await s.refresh(action_step)
        # Captured up front: `_make_published_blueprint`'s default
        # trigger/action blocks are fresh, test-fixture rows (NOT the
        # shared seeded blocks — `delivery_step`'s block IS the shared
        # seeded 'chat' delivery block and must never be deleted). Deleting
        # the Automation below cascades its AutomationSteps away but NOT
        # these independent block rows, so the `finally` block deletes
        # them explicitly (found empirically: a leftover fixture trigger
        # block with the same kind/subtype/enabled as the REAL seeded
        # 'scheduled' block broke `_get_seeded_trigger_block`'s
        # `scalar_one_or_none()` for every test further down this file).
        trigger_block_id, action_block_id = trigger_step.block_id, action_step.block_id

    # This test uses `session_factory` (real, cross-connection-visible
    # commits) rather than the transactional `db` fixture — required both
    # for `unpublish_blueprint`'s fire-and-forget audit write (needs a
    # REALLY committed admin_user_id row visible to its own independent
    # connection — see this file's module-level notes on the same hazard)
    # and for the scheduler-claim step below (a genuinely separate
    # connection). Unlike the `db` fixture, nothing here is rolled back at
    # teardown — `_clean_slate` only TRUNCATEs once per test *file* — so
    # the `finally` block explicitly deletes what this test committed,
    # restoring the "no automation_instances" invariant later tests in
    # this same file rely on (found empirically: this test, if left
    # uncleaned, broke `test_enable_webhook_delivering_blueprint_*` further
    # down the file).
    try:
        app_enabler = _make_app(enabler)
        async with AsyncClient(
            transport=ASGITransport(app=app_enabler), base_url="http://test"
        ) as client:
            enable_resp = await client.post(
                f"/api/automations/blueprints/{blueprint.id}/enable", json={}
            )
            assert enable_resp.status_code == 200, enable_resp.text
            instance_id = enable_resp.json()["instance_id"]

        await unpublish_blueprint(make_actor(enabler), blueprint.id)

        # (1) still listed for the enabler, now marked unpublished/not-enableable.
        async with AsyncClient(
            transport=ASGITransport(app=app_enabler), base_url="http://test"
        ) as client:
            listed = await client.get("/api/automations/blueprints")
        assert listed.status_code == 200
        [row] = listed.json()
        assert row["id"] == str(blueprint.id)
        assert row["published"] is False
        assert row["enabled_for_me"] is True
        assert row["instance_id"] == instance_id
        assert row["enableable"] is False

        # (2) still claimed by the scheduler for the pre-existing enabler.
        async with session_factory() as s:
            result = await s.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == uuid.UUID(instance_id),
                    AutomationInstanceStep.step_id == trigger_step.id,
                )
            )
            instance_trigger_step = result.scalar_one()
            instance_trigger_step.next_run_at = datetime.now(UTC)
            await s.commit()

            claimed = await claim_due_instance_trigger_steps(s, datetime.now(UTC), limit=50)
            claimed_step_ids = {step.step_id for step in claimed}
            await s.rollback()  # never actually run anything — release the row locks
        assert trigger_step.id in claimed_step_ids, (
            "unpublishing must never stop the scheduler from claiming a "
            "pre-existing enabler's own trigger step"
        )

        # (3) not enable-able by a new user — identical to any other
        # unpublished blueprint (test_enable_unpublished_blueprint_404).
        app_newcomer = _make_app(newcomer)
        async with AsyncClient(
            transport=ASGITransport(app=app_newcomer), base_url="http://test"
        ) as client:
            newcomer_enable_resp = await client.post(
                f"/api/automations/blueprints/{blueprint.id}/enable", json={}
            )
        assert newcomer_enable_resp.status_code == 404
    finally:
        async with session_factory() as s:
            await s.execute(
                sa.delete(AutomationInstance).where(AutomationInstance.blueprint_id == blueprint.id)
            )
            await s.execute(sa.delete(Automation).where(Automation.id == blueprint.id))
            await s.commit()
            await s.execute(
                sa.delete(AutomationBlock).where(
                    AutomationBlock.id.in_([trigger_block_id, action_block_id])
                )
            )
            await s.commit()


# ---------------------------------------------------------------------------
# POST /api/automations/blueprints/{id}/enable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enable_unknown_blueprint_404(db):
    user = await _make_user(db)
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{uuid.uuid4()}/enable", json={})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_enable_unpublished_blueprint_404(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user], published=False)
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_enable_someone_elses_private_automation_404(db):
    """A private automation (user_id NOT NULL) is indistinguishable from an
    unknown id here — the 'enable' surface only ever reaches published
    admin blueprints, never another user's own automation."""
    user = await _make_user(db)
    other_owner = await _make_user(db)
    private = Automation(user_id=other_owner.id, display_name="Someone's private automation")
    db.add(private)
    await db.flush()
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{private.id}/enable", json={})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_enable_creates_instance_and_response_shape(db):
    """The enable response is a real ``AutomationOut`` — ``id``/
    ``blueprint_id`` are the shared blueprint's id, ``instance_id`` is the
    caller's own, freshly-created row. A shared blueprint is deliberately
    NOT reachable through the general ``/api/automations``
    list/``/{id}`` routes (those stay scoped to automations the caller
    themselves AUTHORED — ``Automation.user_id == caller`` — since PATCH/
    save-graph/rotate-webhook on that surface mutate the BLUEPRINT row
    itself, which would corrupt a SHARED definition for every other
    enabler); the caller's own state for a shared blueprint is read back
    via ``GET /api/automations/blueprints`` (``enabled_for_me``/
    ``instance_id`` — see test_list_blueprints_shows_enabled_for_me)."""
    user = await _make_user(db)
    blueprint, trigger_step, action_step, delivery_step = await _make_published_blueprint(
        db, offered_to=[user], display_name="Weekly digest"
    )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["id"] == str(blueprint.id)
        assert body["blueprint_id"] == str(blueprint.id)
        assert uuid.UUID(body["instance_id"]) != blueprint.id
        assert body["enabled"] is True
        assert body["status"] == "active"
        assert len(body["steps"]) == 3

        # NOT reachable through the general automations surface — see the
        # docstring above.
        listed = await client.get("/api/automations")
        assert listed.status_code == 200
        assert listed.json() == []
        got = await client.get(f"/api/automations/{blueprint.id}")
        assert got.status_code == 404


@pytest.mark.asyncio
async def test_enable_twice_409(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert first.status_code == 200
        second = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert second.status_code == 409


@pytest.mark.asyncio
async def test_enable_missing_required_param_400(db):
    user = await _make_user(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(db, offered_to=[user])
    # Blank out the blueprint's own default so nothing satisfies "required".
    trigger_step.params = {}
    await db.flush()
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert resp.status_code == 400
    assert "interval_seconds" in resp.text


@pytest.mark.asyncio
async def test_enable_missing_required_param_satisfied_by_body_override(db):
    user = await _make_user(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(db, offered_to=[user])
    trigger_step.params = {}
    await db.flush()
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={"params": {str(trigger_step.id): {"interval_seconds": 60}}},
        )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_enable_unreachable_skill_names_persona_not_skill(db):
    """Rule, re-keyed: a library_skill step
    whose pinned skill none of the caller's connected personas offers is
    refused with 409 naming the PERSONA that offers it — the skill's own
    name must appear NOWHERE in the response (the skill-name redaction
    invariant)."""
    user = await _make_user(db)
    group, skill = await _make_group_and_skill(db)
    # Deliberately no _grant_group call — the caller is not connected to
    # the persona offering the skill.
    action_block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Uses secret skill",
        config={},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.LIBRARY_SKILL,
        source_skill_id=skill.id,
    )
    db.add(action_block)
    await db.flush()
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], action_block=action_block
    )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert resp.status_code == 409, resp.text
    assert skill.name not in resp.text
    assert "Secret Skill" not in resp.text
    assert "Finance" in resp.text
    assert "persona" in resp.text

    # No instance must have been created by the failed attempt.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        blueprints = await client.get("/api/automations/blueprints")
    [row] = blueprints.json()
    assert row["enabled_for_me"] is False
    assert row["instance_id"] is None
    # The listing's own enableable/enableable_reason
    # must reflect the SAME grant gate enable_blueprint enforces — before
    # this fix, a published blueprint pinning an ungranted skill showed as
    # enableable=True with no reason, so the caller filled the whole form
    # only to hit the 409 above.
    assert row["enableable"] is False
    assert row["enableable_reason"] is not None
    assert "Finance" in row["enableable_reason"]
    assert skill.name not in row["enableable_reason"]
    assert "Secret Skill" not in row["enableable_reason"]


@pytest.mark.asyncio
async def test_enable_refusal_names_the_connected_but_disabled_persona(db):
    """When the caller IS connected to the persona offering the
    pinned skill but that persona is disabled, the refusal says so (the
    remedy is re-enabling it, not a connection) — never the skill name."""
    user = await _make_user(db)
    group, skill = await _make_group_and_skill(db)
    await _grant_group(db, user, group)  # connects the caller
    group.enabled = False  # the persona's own enabled flag
    await db.flush()
    action_block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Uses a skill of a disabled persona",
        config={},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.LIBRARY_SKILL,
        source_skill_id=skill.id,
    )
    db.add(action_block)
    await db.flush()
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], action_block=action_block
    )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        listing = await client.get("/api/automations/blueprints")
    assert resp.status_code == 409, resp.text
    assert "Finance" in resp.text and "currently disabled" in resp.text
    assert skill.name not in resp.text and "Secret Skill" not in resp.text
    [row] = listing.json()
    assert row["enableable"] is False
    assert "currently disabled" in row["enableable_reason"]


@pytest.mark.asyncio
async def test_enable_refusal_for_a_disabled_skill_blames_no_persona(db):
    """A DISABLED skill offered by an enabled persona
    the caller is connected to must not be reported as "…persona, which is
    currently disabled" — the refusal says the skill is disabled and names
    neither a persona nor the skill."""
    user = await _make_user(db)
    group, skill = await _make_group_and_skill(db)
    await _grant_group(db, user, group)  # connected, persona enabled
    skill.enabled = False
    await db.flush()
    action_block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Uses a disabled skill",
        config={},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.LIBRARY_SKILL,
        source_skill_id=skill.id,
    )
    db.add(action_block)
    await db.flush()
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], action_block=action_block
    )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        listing = await client.get("/api/automations/blueprints")
    assert resp.status_code == 409, resp.text
    assert "has been disabled by an administrator" in resp.text
    assert "persona" not in resp.text
    assert "Finance" not in resp.text
    assert skill.name not in resp.text and "Secret Skill" not in resp.text
    [row] = listing.json()
    assert row["enableable"] is False
    assert row["enableable_reason"] == "uses a skill that's been disabled"


@pytest.mark.asyncio
async def test_enable_reachable_skill_succeeds(db):
    """The positive mirror of the denial test above — a connection to the
    persona offering the skill lets enable through."""
    user = await _make_user(db)
    group, skill = await _make_group_and_skill(db)
    await _grant_group(db, user, group)
    action_block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Uses granted skill",
        config={},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.LIBRARY_SKILL,
        source_skill_id=skill.id,
    )
    db.add(action_block)
    await db.flush()
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], action_block=action_block, offered_by=group
    )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# DELETE /api/automations/blueprints/{id}/enable  (disable)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disable_not_enabled_404(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/automations/blueprints/{blueprint.id}/enable")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_disable_is_soft_keeps_instance_and_run_history(db):
    """DELETE .../enable is now a SOFT
    disable — the instance row (and any automation_runs history) survives.
    Previously this hard-deleted the instance, destroying run history; that
    destructive behaviour moved to DELETE .../instance (see below)."""
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200
        instance_id = uuid.UUID(enable_resp.json()["instance_id"])

        # Fabricate a run history row for this instance — the whole point
        # of the soft/hard split is that this row survives a soft disable.
        run = AutomationRun(
            instance_id=instance_id, trigger="manual", status=AutomationRunStatus.SUCCESS
        )
        db.add(run)
        await db.flush()
        await db.commit()

        disable_resp = await client.delete(f"/api/automations/blueprints/{blueprint.id}/enable")
        assert disable_resp.status_code == 204

        # The blueprint itself must survive — still listed. The caller's
        # instance also SURVIVES (enabled_for_me stays True — it just
        # tracks "do I have an instance", not "is it currently enabled"),
        # unlike the pre-fix hard-delete which made this False.
        blueprints = await client.get("/api/automations/blueprints")
        [row] = blueprints.json()
        assert row["id"] == str(blueprint.id)
        assert row["enabled_for_me"] is True
        assert row["instance_id"] == str(instance_id)

        # A second POST .../enable now 409s — the instance row is still
        # there (UNIQUE(blueprint_id, user_id)); re-enabling is
        # PATCH .../instance, not a second POST .../enable.
        re_enable = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert re_enable.status_code == 409, re_enable.text

    still_there = await db.get(Automation, blueprint.id)
    assert still_there is not None

    instance = await db.get(AutomationInstance, instance_id)
    assert instance is not None, "soft disable must not delete the instance row"
    assert instance.enabled is False
    assert instance.status == AutomationStatus.DISABLED

    # NOT db.get() — `run` is already in this session's identity map (added
    # above) with expire_on_commit=False, so db.get() would return the
    # cached Python object regardless of the row's real DB state; a real
    # SELECT actually verifies against the database.
    surviving_run = (
        await db.execute(select(AutomationRun).where(AutomationRun.id == run.id))
    ).scalar_one_or_none()
    assert surviving_run is not None, "soft disable must keep automation_runs history"


@pytest.mark.asyncio
async def test_disable_is_idempotent(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200

        first = await client.delete(f"/api/automations/blueprints/{blueprint.id}/enable")
        assert first.status_code == 204
        second = await client.delete(f"/api/automations/blueprints/{blueprint.id}/enable")
        assert second.status_code == 204


@pytest.mark.asyncio
async def test_disable_someone_elses_instance_404(db):
    owner = await _make_user(db)
    other = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[owner, other])
    await db.commit()

    owner_app = _make_app(owner)
    async with AsyncClient(
        transport=ASGITransport(app=owner_app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert resp.status_code == 200

    other_app = _make_app(other)
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        resp = await client.delete(f"/api/automations/blueprints/{blueprint.id}/enable")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_disable_on_own_private_automation_404(db):
    """`disable_blueprint` (soft
    ``DELETE .../enable``) is the FIFTH route on this instance-scoped
    surface that resolves its target purely via ``load_own_instance``; the
    earlier ownership fix only reached the other four
    (``update_instance``/``delete_instance``/``precheck_instance_run``/
    ``resume_instance``). Effect here would have been benign (the
    resulting state is identical to a legitimate ``PATCH /{id}
    {"enabled": false}``), but it is the same missing check on the same
    surface — must 404, and leave the private automation's instance
    untouched (still enabled)."""
    user = await _make_user(db)
    private = await _make_private_automation_with_instance(db, user.id)
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/automations/blueprints/{private.id}/enable")
    assert resp.status_code == 404, resp.text

    surviving_instance = (
        await db.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == private.id)
        )
    ).scalar_one()
    assert surviving_instance.enabled is True, (
        "a rejected DELETE .../enable must never disable the private automation's instance"
    )


# ---------------------------------------------------------------------------
# Ownership across two callers of the same shared blueprint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_users_enabling_same_blueprint_get_independent_instances(db):
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user_a, user_b])
    await db.commit()

    app_a = _make_app(user_a)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        resp_a = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert resp_a.status_code == 200

    app_b = _make_app(user_b)
    async with AsyncClient(transport=ASGITransport(app=app_b), base_url="http://test") as client:
        resp_b = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        blueprints_b = await client.get("/api/automations/blueprints")
    assert resp_b.status_code == 200
    assert resp_a.json()["instance_id"] != resp_b.json()["instance_id"]
    # user_b's own view of the blueprint must show only THEIR instance id,
    # never user_a's.
    [row_b] = blueprints_b.json()
    assert row_b["instance_id"] == resp_b.json()["instance_id"]


# ---------------------------------------------------------------------------
# Another user's private-but-published automation must NOT list
#
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_excludes_another_users_private_but_published_automation(db):
    """``published=True`` alone is not
    enough — the listing filter's ``user_id IS NULL`` half must ALSO hold.
    A row that is somehow BOTH owned by a real user AND published (should
    never happen through any real write path today, but the filter must
    still enforce it defensively) must never list for a different user."""
    user = await _make_user(db)
    other_owner = await _make_user(db)
    private_but_published = Automation(
        user_id=other_owner.id, display_name="Private but published", published=True
    )
    db.add(private_but_published)
    await db.flush()
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blueprints")
    assert resp.status_code == 200
    assert resp.json() == [], (
        "a private automation (user_id NOT NULL) must never list, even when published=True"
    )


# ---------------------------------------------------------------------------
# A blueprint using a disabled block cannot be enabled; listing flags it
#
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enable_disabled_block_400(db):
    user = await _make_user(db)
    blueprint, trigger_step, action_step, delivery_step = await _make_published_blueprint(
        db, offered_to=[user]
    )
    action_block = await db.get(AutomationBlock, action_step.block_id)
    action_block.enabled = False
    await db.flush()
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert resp.status_code == 400, resp.text
    assert "disabled" in resp.text.lower()

    # No instance must have been created by the failed attempt.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        blueprints = await client.get("/api/automations/blueprints")
    [row] = blueprints.json()
    assert row["enabled_for_me"] is False


@pytest.mark.asyncio
async def test_list_flags_enableable_false_for_disabled_block(db):
    user = await _make_user(db)
    enableable_bp, *_ = await _make_published_blueprint(
        db, offered_to=[user], display_name="Enableable"
    )
    disabled_bp, _trigger, disabled_action_step, _delivery = await _make_published_blueprint(
        db, offered_to=[user], display_name="Not enableable"
    )
    disabled_block = await db.get(AutomationBlock, disabled_action_step.block_id)
    disabled_block.enabled = False
    await db.flush()
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blueprints")
    assert resp.status_code == 200
    by_id = {row["id"]: row for row in resp.json()}
    assert by_id[str(enableable_bp.id)]["enableable"] is True
    assert by_id[str(disabled_bp.id)]["enableable"] is False


# ---------------------------------------------------------------------------
# enableable_reason — the human-readable
# reason the blueprint strip renders when enableable is False.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_enableable_reason_null_when_enableable(db):
    user = await _make_user(db)
    await _make_published_blueprint(db, offered_to=[user], display_name="Enableable")

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blueprints")
    assert resp.status_code == 200
    row = resp.json()[0]
    assert row["enableable"] is True
    assert row["enableable_reason"] is None


@pytest.mark.asyncio
async def test_list_enableable_reason_disabled_block(db):
    user = await _make_user(db)
    _bp, _trigger, action_step, _delivery = await _make_published_blueprint(
        db, offered_to=[user], display_name="Not enableable"
    )
    block = await db.get(AutomationBlock, action_step.block_id)
    block.enabled = False
    await db.flush()
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blueprints")
    assert resp.status_code == 200
    row = resp.json()[0]
    assert row["enableable"] is False
    assert row["enableable_reason"] == "uses a step that's been disabled"


@pytest.mark.asyncio
async def test_list_enableable_reason_unpublished(db):
    user = await _make_user(db)
    bp, *_ = await _make_published_blueprint(db, offered_to=[user], display_name="Was Published")
    instance = AutomationInstance(
        blueprint_id=bp.id, user_id=user.id, enabled=True, status="active"
    )
    db.add(instance)
    bp.published = False
    await db.flush()
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blueprints")
    assert resp.status_code == 200
    row = resp.json()[0]
    assert row["published"] is False
    assert row["enableable"] is False
    assert row["enableable_reason"] == "no longer offered by your admin"


# ---------------------------------------------------------------------------
# Unknown param keys are rejected, not silently accepted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enable_unknown_param_key_400(db):
    user = await _make_user(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(db, offered_to=[user])
    trigger_block = await db.get(AutomationBlock, trigger_step.block_id)
    trigger_block.parameter_schema = {
        "required": ["interval_seconds"],
        "properties": {"interval_seconds": {"type": "integer"}},
    }
    await db.flush()
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={
                "params": {
                    str(trigger_step.id): {
                        "interval_seconds": 3600,
                        "not_a_real_param": "surprise",
                    }
                }
            },
        )
    assert resp.status_code == 400, resp.text
    assert "not_a_real_param" in resp.text


# ---------------------------------------------------------------------------
# POST /api/automations/blueprints/{id}/enable — webhook DELIVERY half
# The trigger-webhook half (minting the inbound webhook credential on enable)
# is covered in test_automation_webhooks.py's
# test_enable_webhook_triggered_blueprint_mints_working_credential; this
# section covers the delivery-webhook half, which had
# ZERO coverage — deleting either the mint or the delivery_target_url/
# SSRF gate in enable_blueprint left every other test in this file green.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enable_webhook_delivering_blueprint_mints_credential(db):
    """The happy path that lacked coverage: enabling a blueprint
    whose DELIVERY step is delivery/webhook mints a per-INSTANCE outbound
    credential and returns it exactly once, mirroring create_automation's
    own contract. Mutation-provable: commenting out enable_blueprint's
    `if is_webhook_delivery:` mint block turns this red (webhook_secret is
    None / no row) while every OTHER test in this file (and
    test_automation_delivery_webhooks.py's 83) stays green."""
    user = await _make_user(db)
    webhook_block = await _make_webhook_delivery_block(db)
    blueprint, _trigger_step, _action_step, delivery_step = await _make_published_blueprint(
        db, offered_to=[user], delivery_block=webhook_block
    )
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={"delivery_target_url": "https://example.com/hook"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["delivery_webhook_secret"], (
        "enabling a webhook-delivering blueprint must mint a working credential"
    )
    assert body["delivery_webhook_auth_type"] == "token"
    instance_id = uuid.UUID(body["instance_id"])

    row = (
        await db.execute(
            select(AutomationDeliveryWebhook).where(
                AutomationDeliveryWebhook.instance_id == instance_id,
                AutomationDeliveryWebhook.step_id == delivery_step.id,
            )
        )
    ).scalar_one()
    assert row.target_url == "https://example.com/hook"
    assert row.automation_id == blueprint.id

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
async def test_enable_webhook_delivering_blueprint_missing_target_url_400(db):
    """delivery_target_url is REQUIRED to enable a webhook-delivering
    blueprint — mutation-provable: commenting out the `if not body.
    delivery_target_url:` 400 in enable_blueprint turns this red while the
    rest of this file's 400/409/200 assertions stay green (nothing else
    exercises this branch)."""
    user = await _make_user(db)
    webhook_block = await _make_webhook_delivery_block(db)
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], delivery_block=webhook_block
    )
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={},  # delivery_target_url intentionally omitted
        )
    assert resp.status_code == 400, resp.text

    rows = (await db.execute(select(AutomationDeliveryWebhook))).scalars().all()
    assert rows == [], "no automation_delivery_webhooks row must be created on a 400"
    instances = (await db.execute(select(AutomationInstance))).scalars().all()
    assert instances == [], "no instance must be created when enable is rejected"


@pytest.mark.asyncio
async def test_enable_webhook_delivering_blueprint_ssrf_rejected_400(db, monkeypatch):
    """A delivery_target_url resolving to a private address is rejected by
    the REAL validate_delivery_url SSRF guard → 400, and nothing is
    created. Drives the real guard (only DNS is mocked, mirroring
    test_automation_delivery_webhooks.py's own pattern) rather than
    mocking validate_delivery_url itself, so this test actually exercises
    the security gate, not a stand-in for it — mutation-provable the same
    way as the missing-URL test above."""
    _mock_dns_to_private_ip(monkeypatch)
    user = await _make_user(db)
    webhook_block = await _make_webhook_delivery_block(db)
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], delivery_block=webhook_block
    )
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={"delivery_target_url": "https://internal.example.com/hook"},
        )
    assert resp.status_code == 400, resp.text

    rows = (await db.execute(select(AutomationDeliveryWebhook))).scalars().all()
    assert rows == [], "no automation_delivery_webhooks row must be created on a rejected URL"
    instances = (await db.execute(select(AutomationInstance))).scalars().all()
    assert instances == [], "no instance must be created when enable is rejected"


@pytest.mark.asyncio
async def test_enable_unrecognised_integrity_error_re_raises_not_swallowed_as_409(db):
    """enable_blueprint's IntegrityError catch is
    narrowed to the two constraint names it actually knows how to explain
    (the instance-uniqueness race and the two webhook-sidecar step_id
    uniqueness races) — anything else must re-raise as a plain 500, not
    the webhook-collision 409 (specific- and actionable-sounding, but
    WRONG for an unrelated integrity failure). Mutation-provable the other
    direction too: widening the narrowed `if constraint in (...)` back to
    an unconditional ConflictError turns this red (409 instead of 500).

    rebuilt the fake ``e.orig`` here so
    ``constraint_name`` sits on ``__cause__`` instead of directly on
    ``e.orig`` itself, matching the REAL asyncpg driver's shape (under
    asyncpg, ``e.orig`` is SQLAlchemy's own DBAPI wrapper, which has NO
    ``constraint_name`` at all; the real one lives one level down, on
    ``e.orig.__cause__`` — see ``integrity_error_constraint_name``'s own
    docstring).

    (test-quality correction, no behaviour
    change): that rebuild does NOT make this test cover constraint-name
    RESOLUTION — it stays green under a mutation (``integrity_error_
    constraint_name`` reverted to the pre-fix bare ``getattr(e.orig,
    "constraint_name", None)``) exactly as it must, since an UNRECOGNISED
    constraint name re-raises as a 500 whether or not resolution works
    correctly; only an unrelated fixed literal (``"some_unrelated_
    constraint"``) is asserted here. This test's actual job — and the
    thing its own mutation-red tail below proves — is the NARROWING
    itself: that `enable_blueprint`'s ``if constraint in (...)`` dispatch
    re-raises a name it doesn't recognise rather than reporting it as the
    (specific- and actionable-sounding, but WRONG) webhook-collision 409.
    Constraint-name RESOLUTION is covered separately, by the two REAL,
    unmocked positive tests added alongside the constraint-name fix (`test_automation_webhooks
    .py::test_enable_second_user_shared_webhook_blueprint_gets_409_not_
    500` and this file's own `test_enable_toctou_race_on_same_user_same_
    blueprint_gets_409`), which drive an actual asyncpg UNIQUE violation
    end-to-end and would go red if resolution broke again."""
    user = await _make_user(db)
    webhook_block = await _make_webhook_delivery_block(db)
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], delivery_block=webhook_block
    )
    await db.commit()
    app = _make_app(user)

    class _FakeCause(Exception):
        constraint_name = "some_unrelated_constraint"

    class _FakeOrig(Exception):
        pass

    async def _boom(*args, **kwargs):
        orig = _FakeOrig()
        orig.__cause__ = _FakeCause()
        raise IntegrityError("INSERT ...", {}, orig)

    # An UNHANDLED (not domain-translated) exception makes Starlette's
    # ServerErrorMiddleware re-raise after sending the 500 response (so a
    # real server can log it) — raise_app_exceptions=False tells
    # ASGITransport to hand back that already-built 500 response instead
    # of re-raising, mirroring what a real HTTP client sees.
    with patch("backend.services.automation_blueprints.mint_delivery_webhook", side_effect=_boom):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            resp = await client.post(
                f"/api/automations/blueprints/{blueprint.id}/enable",
                json={"delivery_target_url": "https://example.com/hook"},
            )
    assert resp.status_code == 500, resp.text
    assert "already claimed by another enabler" not in resp.text


@pytest.mark.asyncio
async def test_enable_toctou_race_on_same_user_same_blueprint_gets_409(db, monkeypatch):
    """Exercises the OTHER named constraint in
    ``enable_blueprint``'s ``except IntegrityError`` dispatch,
    ``uq_automation_instances_blueprint_user`` (which a ``getattr`` bug
    once made dead code, since the dispatch could never match ANY constraint name). Rather than
    driving genuine cross-connection concurrency (this repo's heavyweight
    pattern for that, ``test_automation_engine_concurrency.py``, needs
    real committed sessions — overkill for exercising one exception
    branch), this drives the REAL DB constraint by bypassing the
    pre-check the same way a genuine race would: an instance for
    (blueprint_id, user_id) already exists when ``enable_blueprint``'s own
    SAVEPOINT flush runs, because ``load_own_instance`` is patched to
    report "no existing instance" for exactly the ONE call that guards
    against it — the real UNIQUE(blueprint_id, user_id) violation this
    produces at flush() is not simulated in any way."""
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    blueprint_id = blueprint.id  # captured now — a post-rollback attribute
    # access below would need a lazy-load IO the sync ORM machinery can't do

    # A real, already-committed instance for (blueprint.id, user.id) — the
    # thing a genuine second, concurrent enable would race against.
    existing_instance = AutomationInstance(
        blueprint_id=blueprint_id,
        user_id=user.id,
        enabled=True,
        status=AutomationStatus.ACTIVE,
    )
    db.add(existing_instance)
    await db.commit()

    app = _make_app(user)

    import backend.services.automation_blueprints as blueprints_svc

    real_load_own_instance = blueprints_svc.load_own_instance
    call_count = 0

    async def _bypass_precheck_once(db_, blueprint_id_, user_id_):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return None  # simulate the race: precheck sees no instance yet
        return await real_load_own_instance(db_, blueprint_id_, user_id_)

    with patch(
        "backend.services.automation_blueprints.load_own_instance",
        side_effect=_bypass_precheck_once,
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            resp = await client.post(f"/api/automations/blueprints/{blueprint_id}/enable", json={})
    assert resp.status_code == 409, resp.text
    assert "already enabled" in resp.text
    # No follow-up query against `db` here: the real flush() failure this
    # test drives leaves the shared transactional-fixture session needing
    # an explicit `db.rollback()` before further use (production's real
    # per-request session gets this for free via its own __aexit__ on the
    # way out of `session()`; the fixture's `_PassthroughSession`
    # deliberately never touches the shared session on exit — see its own
    # docstring) — but this session is bound directly to the fixture's
    # externally-managed connection (`conn.begin()`), so `db.rollback()`
    # here rolls back to THAT connection's start, undoing this test's own
    # setup along with it (verified directly: a probe against this exact
    # binding shape showed `session.commit()` never creates an
    # independently-recoverable checkpoint the way a real top-level commit
    # would). The "no half-written instance survives" half of the SAVEPOINT
    # guarantee is exactly what `test_enable_twice_409` and the other
    # rejected-enable tests already demonstrate via THEIR sequential (no
    # rollback needed) shape; this test's job is narrower — proving THIS
    # constraint's dispatch branch is live, not re-proving the SAVEPOINT
    # itself.


# ---------------------------------------------------------------------------
# DELETE /api/automations/blueprints/{id}/instance — HARD delete
#
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_instance_not_enabled_404(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/automations/blueprints/{blueprint.id}/instance")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_delete_instance_someone_elses_404(db):
    owner = await _make_user(db)
    other = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[owner, other])
    await db.commit()

    owner_app = _make_app(owner)
    async with AsyncClient(
        transport=ASGITransport(app=owner_app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert resp.status_code == 200

    other_app = _make_app(other)
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        resp = await client.delete(f"/api/automations/blueprints/{blueprint.id}/instance")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_delete_instance_on_own_private_automation_404(db):
    """``load_own_instance`` finds an instance
    for ANY blueprint the caller has one of — including their OWN private
    automation, which is 1:1 blueprint:instance. Before this fix, DELETE
    .../instance against the caller's own private automation hard-deleted
    its ONLY instance while leaving the blueprint row itself behind —
    orphaning it (invisible to GET /api/automations, 500 on GET/PATCH
    /{id}, unclaimable by the scheduler) instead of deleting the whole
    automation the way the general-purpose DELETE /{id} surface does.
    Must 404 instead, and leave BOTH the automation and its instance
    completely untouched."""
    user = await _make_user(db)
    private = await _make_private_automation_with_instance(db, user.id)
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/automations/blueprints/{private.id}/instance")
    assert resp.status_code == 404, resp.text

    assert await db.get(Automation, private.id) is not None, (
        "the private automation must survive a rejected .../instance call"
    )
    surviving_instance = (
        await db.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == private.id)
        )
    ).scalar_one_or_none()
    assert surviving_instance is not None, (
        "the private automation's instance must survive a rejected .../instance call"
    )


@pytest.mark.asyncio
async def test_delete_instance_hard_deletes_run_history_and_allows_reenable(db):
    """The destructive counterpart to the soft disable above: the instance
    row (and its run history) is actually GONE, and a fresh POST .../enable
    now succeeds again (UNIQUE(blueprint_id, user_id) has nothing left to
    collide with)."""
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200
        instance_id = uuid.UUID(enable_resp.json()["instance_id"])

        run = AutomationRun(
            instance_id=instance_id, trigger="manual", status=AutomationRunStatus.SUCCESS
        )
        db.add(run)
        await db.flush()
        run_id = run.id
        await db.commit()

        delete_resp = await client.delete(f"/api/automations/blueprints/{blueprint.id}/instance")
        assert delete_resp.status_code == 204

        re_enable = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert re_enable.status_code == 200, re_enable.text
        assert re_enable.json()["instance_id"] != str(instance_id)

    assert await db.get(AutomationInstance, instance_id) is None
    # NOT db.get() — `run` is already in this session's identity map (added
    # above), so db.get() would short-circuit to the stale in-memory object
    # without re-querying; a real SELECT reflects the DB-level CASCADE.
    surviving_run = (
        await db.execute(select(AutomationRun).where(AutomationRun.id == run_id))
    ).scalar_one_or_none()
    assert surviving_run is None, "hard delete must CASCADE-delete automation_runs history"
    assert await db.get(Automation, blueprint.id) is not None, (
        "the shared blueprint row must survive a hard instance delete"
    )


# ---------------------------------------------------------------------------
# GET /api/automations/blueprints/{id}/instance
#
# Seen when driving the real automation instance view UI against a real
# backend: the general GET /api/automations/{id} 404s a shared blueprint
# for EVERY enabler (it scopes on automation.user_id == caller, which a
# shared blueprint's NULL user_id can never satisfy) — this route is the
# instance-scoped plain read that was missing.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_instance_not_enabled_404(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/automations/blueprints/{blueprint.id}/instance")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_get_instance_someone_elses_404(db):
    owner = await _make_user(db)
    other = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[owner, other])
    await db.commit()
    app_owner = _make_app(owner)
    async with AsyncClient(transport=ASGITransport(app=app_owner), base_url="http://test") as c:
        resp = await c.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert resp.status_code == 200, resp.text

    app_other = _make_app(other)
    async with AsyncClient(transport=ASGITransport(app=app_other), base_url="http://test") as c:
        resp = await c.get(f"/api/automations/blueprints/{blueprint.id}/instance")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_get_instance_returns_the_callers_own_instance_the_general_route_would_404(db):
    """The exact regression this route fixes: GET /api/automations/{id}
    404s an enabler of a shared blueprint (ownership-scoped to the
    blueprint's OWN user_id, which is NULL for a shared one), while THIS
    route succeeds for that same caller."""
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], display_name="Shared Blueprint"
    )
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text
        instance_id = enable_resp.json()["instance_id"]

        general_resp = await client.get(f"/api/automations/{blueprint.id}")
        assert general_resp.status_code == 404, (
            "sanity: the general route must still 404 here — this is the bug this "
            "route exists to work around, not something this route changes"
        )

        resp = await client.get(f"/api/automations/blueprints/{blueprint.id}/instance")
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == str(blueprint.id)
    assert body["instance_id"] == instance_id
    assert body["display_name"] == "Shared Blueprint"
    assert len(body["steps"]) == 3


@pytest.mark.asyncio
async def test_get_instance_two_enablers_of_the_same_blueprint_never_cross(db):
    """The existing 404 tests use a caller with NO
    instance at all, so `load_own_instance` already returns None and the
    404 fires upstream of any ownership filter — they can't prove the
    filter itself does anything. The one shape a SHARED blueprint actually
    makes possible — two enablers, BOTH holding a real instance — is what
    this test covers: A's own instance_id must never be handed back to B."""
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user_a, user_b], display_name="Shared Blueprint"
    )
    await db.commit()

    app_a = _make_app(user_a)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        enable_a = await _enable(client, blueprint.id)
    instance_id_a = enable_a["instance_id"]

    app_b = _make_app(user_b)
    async with AsyncClient(transport=ASGITransport(app=app_b), base_url="http://test") as client:
        enable_b = await _enable(client, blueprint.id)
        resp_b = await client.get(f"/api/automations/blueprints/{blueprint.id}/instance")
    instance_id_b = enable_b["instance_id"]

    assert instance_id_a != instance_id_b, "sanity: two enablers must get distinct instances"
    assert resp_b.status_code == 200
    assert resp_b.json()["instance_id"] == instance_id_b
    assert resp_b.json()["instance_id"] != instance_id_a


@pytest.mark.asyncio
async def test_run_history_two_enablers_of_the_same_blueprint_never_cross(db):
    """The run-history twin of the test above. A's own
    run history must never leak into B's GET /{id}/runs, and B (who has
    never run their own instance) must see an empty list, not A's rows."""
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user_a, user_b], display_name="Shared Blueprint"
    )
    await db.commit()

    app_a = _make_app(user_a)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        enable_a = await _enable(client, blueprint.id)
    instance_id_a = enable_a["instance_id"]

    app_b = _make_app(user_b)
    async with AsyncClient(transport=ASGITransport(app=app_b), base_url="http://test") as client:
        await _enable(client, blueprint.id)

    db.add(
        AutomationRun(
            instance_id=instance_id_a, trigger="manual", status=AutomationRunStatus.SUCCESS
        )
    )
    await db.commit()

    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        resp_a = await client.get(f"/api/automations/{blueprint.id}/runs")
    async with AsyncClient(transport=ASGITransport(app=app_b), base_url="http://test") as client:
        resp_b = await client.get(f"/api/automations/{blueprint.id}/runs")

    assert resp_a.status_code == 200
    assert len(resp_a.json()) == 1
    assert resp_b.status_code == 200
    assert resp_b.json() == [], "B must never see A's run history for the same shared blueprint"


# ---------------------------------------------------------------------------
# PATCH /api/automations/blueprints/{id}/instance
#
# ---------------------------------------------------------------------------


async def _enable(client: AsyncClient, blueprint_id) -> dict:
    resp = await client.post(f"/api/automations/blueprints/{blueprint_id}/enable", json={})
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_patch_instance_not_enabled_404(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance", json={"enabled": False}
        )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_patch_instance_someone_elses_404(db):
    owner = await _make_user(db)
    other = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[owner, other])
    await db.commit()

    owner_app = _make_app(owner)
    async with AsyncClient(
        transport=ASGITransport(app=owner_app), base_url="http://test"
    ) as client:
        await _enable(client, blueprint.id)

    other_app = _make_app(other)
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance", json={"enabled": False}
        )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_patch_instance_on_own_private_automation_404(db):
    """The PATCH twin of the DELETE test above.
    The caller's own private automation must 404 here too, and its
    instance must be left completely untouched (not soft-disabled, not
    re-enabled — whatever it was before the rejected call)."""
    user = await _make_user(db)
    private = await _make_private_automation_with_instance(db, user.id)
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            f"/api/automations/blueprints/{private.id}/instance", json={"enabled": False}
        )
    assert resp.status_code == 404, resp.text

    instance = (
        await db.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == private.id)
        )
    ).scalar_one()
    assert instance.enabled is True, (
        "PATCH .../instance must never mutate a private automation's instance"
    )


@pytest.mark.asyncio
async def test_patch_instance_disable_then_reenable(db):
    """PATCH .../instance is the re-enable path after a soft disable
    (DELETE .../enable) — a second POST .../enable would 409."""
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _enable(client, blueprint.id)
        disable_resp = await client.delete(f"/api/automations/blueprints/{blueprint.id}/enable")
        assert disable_resp.status_code == 204

        patch_resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance", json={"enabled": True}
        )
        assert patch_resp.status_code == 200, patch_resp.text
        body = patch_resp.json()
        assert body["enabled"] is True
        assert body["status"] == "active"
        trigger_out = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
        assert trigger_out["next_run_at"] is not None, (
            "re-enabling must recompute the trigger step's scheduler cursor"
        )


@pytest.mark.asyncio
async def test_patch_instance_params_missing_required_400(db):
    user = await _make_user(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _enable(client, blueprint.id)
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance",
            json={"params": {str(trigger_step.id): {}}},
        )
    assert resp.status_code == 400, resp.text
    assert "interval_seconds" in resp.text


@pytest.mark.asyncio
async def test_patch_instance_params_unknown_key_400(db):
    user = await _make_user(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(db, offered_to=[user])
    trigger_block = await db.get(AutomationBlock, trigger_step.block_id)
    trigger_block.parameter_schema = {
        "required": ["interval_seconds"],
        "properties": {"interval_seconds": {"type": "integer"}},
    }
    await db.flush()
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _enable(client, blueprint.id)
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance",
            json={"params": {str(trigger_step.id): {"interval_seconds": 60, "bogus_key": "nope"}}},
        )
    assert resp.status_code == 400, resp.text
    assert "bogus_key" in resp.text


@pytest.mark.asyncio
async def test_patch_instance_params_writes_instance_only_never_blueprint(db):
    """The load-bearing boundary of the instance-scoped surface: PATCH .../instance must
    NEVER touch the shared blueprint's own automation_steps row — only a
    private blueprint's own author may do that (PATCH /{id}).

    Also covers the SAME-key case for this branch:
    a TRIGGER step's params are stored in the normalized two-key
    ``{interval_seconds, daily_at}`` shape (mirroring the `schedule`
    branch's own schedule fix) and the trigger cursor is actually recomputed —
    before this fix, this branch never recomputed `next_run_at` at all,
    so the response's own params and its cursor would have silently
    disagreed (params: interval_seconds=120, but next_run_at still
    pointing at the stale enable-time +3600s cursor)."""
    user = await _make_user(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(db, offered_to=[user])
    original_blueprint_params = dict(trigger_step.params)
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await _enable(client, blueprint.id)
        instance_id = uuid.UUID(enabled["instance_id"])
        old_next_run_at = next(
            s["next_run_at"] for s in enabled["steps"] if s["role"] == StepRole.TRIGGER
        )
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance",
            json={"params": {str(trigger_step.id): {"interval_seconds": 120}}},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        trigger_out = next(s for s in body["steps"] if s["id"] == str(trigger_step.id))
        assert trigger_out["params"] == {
            "interval_seconds": 120,
            "cron": None,
            "timezone": None,
            "jitter_seconds": None,
        }
        assert trigger_out["next_run_at"] is not None
        assert trigger_out["next_run_at"] != old_next_run_at, (
            "a params PATCH changing a trigger step's own interval must recompute the cursor"
        )

    await db.refresh(trigger_step)
    assert trigger_step.params == original_blueprint_params, (
        "PATCH .../instance must never write the shared blueprint step's own params"
    )

    inst_step = (
        await db.execute(
            select(AutomationInstanceStep).where(
                AutomationInstanceStep.instance_id == instance_id,
                AutomationInstanceStep.step_id == trigger_step.id,
            )
        )
    ).scalar_one()
    assert inst_step.params == {
        "interval_seconds": 120,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@pytest.mark.asyncio
async def test_patch_instance_schedule_same_key_recomputes_trigger_cursor(db):
    """The ORIGINAL (same-key) case: the blueprint's own trigger default and
    the PATCH both name interval_seconds, so the shallow instance-overlay
    bug (see the cross-key tests below) can never surface here — kept as a basic "a schedule
    PATCH actually recomputes something" smoke test, now clearly labelled
    as the weaker, same-key case rather than standing in for the cross-key
    one (this file's PREVIOUS version had only
    this test under the misleading name ...recomputes_trigger_cursor)."""
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await _enable(client, blueprint.id)
        old_next_run_at = next(
            s["next_run_at"] for s in enabled["steps"] if s["role"] == StepRole.TRIGGER
        )
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance",
            json={"schedule": {"interval_seconds": 120}},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
    trigger_out = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_out["params"] == {
        "interval_seconds": 120,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }
    assert trigger_out["next_run_at"] is not None
    assert trigger_out["next_run_at"] != old_next_run_at


@pytest.mark.asyncio
async def test_patch_instance_schedule_cross_key_survives_scheduler_recompute(db):
    """The
    blueprint's own trigger default is interval_seconds-only (3600); the
    PATCH switches the CALLER's schedule to daily_at, a DIFFERENT schedule
    key. `effective_step_params` is a SHALLOW, key-by-key overlay
    ({**blueprint, **instance}) — before this fix, an instance dict holding
    only {"cron": "0 8 * * *"} left the blueprint's own
    interval_seconds:3600 visible through the overlay, and the scheduler
    gives interval_seconds precedence whenever both are present
    (scheduler.py::_compute_next_run_at). The PATCH response's OWN cursor
    was computed from the request's schedule keys alone, so it looked
    correct in isolation — but the scheduler's post-run recompute goes
    through the STORED overlay instead, and would silently revert to
    hourly forever. This test proves both computations agree, going
    through the exact same overlay function the scheduler itself uses —
    not just asserting the PATCH response looks right on its own."""
    user = await _make_user(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(db, offered_to=[user])
    assert trigger_step.params == {"interval_seconds": 3600}, (
        "test assumes the blueprint's own trigger default is interval_seconds-only"
    )
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await _enable(client, blueprint.id)
        instance_id = uuid.UUID(enabled["instance_id"])
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance",
            json={"schedule": {"cron": "0 8 * * *"}},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

    trigger_out = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
    # The response itself must no longer be self-contradictory: previously
    # it showed BOTH interval_seconds:3600 (leaked from the blueprint) AND
    # daily_at:"08:00" in `params`, while `next_run_at` already reflected
    # only the daily cursor — a visible contradiction.
    # Now the instance overlay explicitly clears the
    # key it didn't choose, so the effective params shown are unambiguous.
    assert trigger_out["params"] == {
        "interval_seconds": None,
        "cron": "0 8 * * *",
        "timezone": None,
        "jitter_seconds": None,
    }
    patch_next_run_at = _parse_iso(trigger_out["next_run_at"])
    assert (patch_next_run_at.hour, patch_next_run_at.minute) == (8, 0), (
        "the PATCH response's own cursor must reflect the new daily_at, not the old interval"
    )

    # Reproduce the SCHEDULER's own post-run recompute directly — the exact
    # overlay `scheduler.py` performs (effective_step_params(blueprint_
    # step.params, instance_step.params) -> compute_next_run_at) — rather
    # than running a real scheduler tick, to isolate precisely whether the
    # STORED instance params leave the blueprint's other schedule key
    # visible through the overlay.
    inst_step = (
        await db.execute(
            select(AutomationInstanceStep).where(
                AutomationInstanceStep.instance_id == instance_id,
                AutomationInstanceStep.step_id == trigger_step.id,
            )
        )
    ).scalar_one()
    await db.refresh(trigger_step, attribute_names=["block"])
    caps = (trigger_step.block.caps if trigger_step.block else None) or {}
    recomputed = compute_next_run_at(
        effective_step_params(trigger_step.params, inst_step.params), caps
    )
    assert recomputed is not None
    assert (recomputed.hour, recomputed.minute) == (8, 0), (
        "the scheduler's post-run recompute must ALSO land on the daily 08:00 cursor — "
        "not +1h from interval_seconds leaking through the shallow overlay"
    )
    assert recomputed == patch_next_run_at, (
        "the PATCH response's cursor and the scheduler's later recompute must never disagree"
    )


@pytest.mark.asyncio
async def test_patch_instance_params_cross_key_survives_scheduler_recompute(db):
    """The same defect the `schedule` branch had, reproduced through the `params` branch instead,
    against the REAL SEEDED trigger/scheduled block (no `required` list —
    see `_get_seeded_trigger_block`'s own docstring for why a fixture
    block can never reach this branch at all)."""
    user = await _make_user(db)
    seeded_trigger_block = await _get_seeded_trigger_block(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(
        db, offered_to=[user], trigger_block=seeded_trigger_block
    )
    assert trigger_step.params == {"interval_seconds": 3600}
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await _enable(client, blueprint.id)
        instance_id = uuid.UUID(enabled["instance_id"])
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance",
            json={"params": {str(trigger_step.id): {"cron": "0 8 * * *"}}},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

    trigger_out = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_out["params"] == {
        "interval_seconds": None,
        "cron": "0 8 * * *",
        "timezone": None,
        "jitter_seconds": None,
    }, "the blueprint's interval_seconds must not leak through the params overlay"
    patch_next_run_at = _parse_iso(trigger_out["next_run_at"])
    assert (patch_next_run_at.hour, patch_next_run_at.minute) == (8, 0)

    inst_step = (
        await db.execute(
            select(AutomationInstanceStep).where(
                AutomationInstanceStep.instance_id == instance_id,
                AutomationInstanceStep.step_id == trigger_step.id,
            )
        )
    ).scalar_one()
    await db.refresh(trigger_step, attribute_names=["block"])
    caps = (trigger_step.block.caps if trigger_step.block else None) or {}
    recomputed = compute_next_run_at(
        effective_step_params(trigger_step.params, inst_step.params), caps
    )
    assert recomputed is not None
    assert (recomputed.hour, recomputed.minute) == (8, 0), (
        "the scheduler's post-run recompute must ALSO land on 08:00, not +1h"
    )
    assert recomputed == patch_next_run_at


@pytest.mark.asyncio
async def test_patch_instance_params_empty_override_restores_blueprint_cursor(db):
    """REGRESSION: an EMPTY params
    override for a TRIGGER step (`{"params": {<trigger_step_id>: {}}}`) is "I have no override for
    this step" (`InstanceUpdateRequest.params`'s own docstring: "a step id
    absent from this map is left untouched" — an empty dict for a step
    that IS named is the same "no override" intent), and must fall
    through to the blueprint's own schedule — NOT null both schedule keys
    and clear the cursor, which silently and permanently stops the
    automation from ever firing again (no error, no log; the instance
    stays enabled/active forever with next_run_at NULL,
    unclaimable by the scheduler). Against the SEEDED trigger block (no
    `required` list — the empty override must pass validation) for the
    same reason as the other cross-key tests: the fixture block's own
    `required: ["interval_seconds"]` would reject `{}` before this branch
    is ever reached."""
    user = await _make_user(db)
    seeded_trigger_block = await _get_seeded_trigger_block(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(
        db, offered_to=[user], trigger_block=seeded_trigger_block
    )
    assert trigger_step.params == {"interval_seconds": 3600}
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await _enable(client, blueprint.id)
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance",
            json={"params": {str(trigger_step.id): {}}},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

    assert body["enabled"] is True
    assert body["status"] == "active"
    trigger_out = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_out["next_run_at"] is not None, (
        "an empty params override must NOT clear the trigger cursor — the automation "
        "would then never fire again with no error and no way to notice"
    )
    next_run_at = _parse_iso(trigger_out["next_run_at"])
    # The blueprint's own interval_seconds: 3600 default must be what's
    # actually in effect — the same cursor `enable` itself produced.
    enable_next_run_at = _parse_iso(
        next(s["next_run_at"] for s in enabled["steps"] if s["role"] == StepRole.TRIGGER)
    )
    assert abs((next_run_at - enable_next_run_at).total_seconds()) < 5, (
        "an empty override must restore the blueprint's own interval_seconds cursor"
    )


@pytest.mark.asyncio
async def test_enable_empty_params_override_keeps_blueprint_cursor(db):
    """The sibling case, at ENABLE time — an
    empty params override for a TRIGGER step must leave the blueprint's
    own schedule in effect (this site already had the correct guard;
    covering it directly alongside the PATCH-side regression test so the
    two sites' behaviour on the identical input is pinned together, not
    just asserted separately in each one's own cross-key test)."""
    user = await _make_user(db)
    seeded_trigger_block = await _get_seeded_trigger_block(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(
        db, offered_to=[user], trigger_block=seeded_trigger_block
    )
    assert trigger_step.params == {"interval_seconds": 3600}
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={"params": {str(trigger_step.id): {}}},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    trigger_out = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
    # `automation_out` now renders a TRIGGER step's params
    # through `effective_trigger_params`, not the bare merge — an empty
    # override still leaves `interval_seconds` at the blueprint's own
    # value (untouched, as this test's name promises), but that value's
    # mere PRESENCE in the instance-step's copied-down params (`enable_
    # blueprint` mirrors the blueprint's own params verbatim for an empty
    # override) now reads as "the instance owns the whole schedule,"
    # explicitly nulling the sibling key — same no-computed-value-change
    # rule the cross-key fixes already established for a
    # DIFFERING override; this test's blueprint has no `daily_at` to leak,
    # so only the explicit-null shape is new here.
    assert trigger_out["params"] == {
        "interval_seconds": 3600,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }, "an empty enable-time override must leave the blueprint's own schedule untouched"
    assert trigger_out["next_run_at"] is not None


@pytest.mark.asyncio
async def test_enable_schedule_override_cross_key_no_leak(db):
    """The same cross-key leak, at ENABLE time:
    `enable_blueprint`'s own `{**step.params, **body.params[step.id]}`
    merge had the identical defect. Uses the SEEDED trigger block for the
    same reason as the params-branch test above."""
    user = await _make_user(db)
    seeded_trigger_block = await _get_seeded_trigger_block(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(
        db, offered_to=[user], trigger_block=seeded_trigger_block
    )
    assert trigger_step.params == {"interval_seconds": 3600}
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={"params": {str(trigger_step.id): {"cron": "0 8 * * *"}}},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    trigger_out = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_out["params"] == {
        "interval_seconds": None,
        "cron": "0 8 * * *",
        "timezone": None,
        "jitter_seconds": None,
    }, (
        "an enable-time daily_at override must null the blueprint's own interval_seconds, "
        "not leave both keys present (interval_seconds would then win at every recompute)"
    )
    next_run_at = _parse_iso(trigger_out["next_run_at"])
    assert (next_run_at.hour, next_run_at.minute) == (8, 0), (
        "the enable response's own cursor must reflect the daily override, not hourly"
    )


@pytest.mark.asyncio
async def test_enable_cron_with_timezone_override_nulls_interval_and_keeps_the_zone(db):
    """A cron override owns the whole schedule and the timezone
    travels with it."""
    user = await _make_user(db)
    seeded_trigger_block = await _get_seeded_trigger_block(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(
        db, offered_to=[user], trigger_block=seeded_trigger_block
    )
    await db.commit()
    app = _make_app(user)
    override = {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={"params": {str(trigger_step.id): override}},
        )
    assert resp.status_code == 200, resp.text
    trigger_out = next(s for s in resp.json()["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_out["params"] == {"interval_seconds": None, "jitter_seconds": None, **override}
    next_run_at = _parse_iso(trigger_out["next_run_at"])
    assert next_run_at.astimezone(ZoneInfo("Europe/Berlin")).weekday() == 0
    assert next_run_at.astimezone(ZoneInfo("Europe/Berlin")).hour == 9


@pytest.mark.asyncio
async def test_enable_interval_override_nulls_the_blueprints_cron_and_timezone(db):
    """The reverse: an interval override must not leave the
    blueprint's cron (or its zone) visible."""
    user = await _make_user(db)
    seeded_trigger_block = await _get_seeded_trigger_block(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(
        db, offered_to=[user], trigger_block=seeded_trigger_block
    )
    trigger_step.params = {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={"params": {str(trigger_step.id): {"interval_seconds": 600}}},
        )
    assert resp.status_code == 200, resp.text
    trigger_out = next(s for s in resp.json()["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_out["params"] == {
        "interval_seconds": 600,
        "cron": None,
        "timezone": None,
        "jitter_seconds": None,
    }


@pytest.mark.asyncio
async def test_enable_cron_override_without_timezone_is_read_in_utc_not_the_blueprints_zone(db):
    """The timezone travels with the cron: overriding only the cron expression
    does not inherit the blueprint's zone."""
    user = await _make_user(db)
    seeded_trigger_block = await _get_seeded_trigger_block(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(
        db, offered_to=[user], trigger_block=seeded_trigger_block
    )
    trigger_step.params = {"cron": "0 9 * * 1", "timezone": "Europe/Berlin"}
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={"params": {str(trigger_step.id): {"cron": "30 7 * * *"}}},
        )
    assert resp.status_code == 200, resp.text
    trigger_out = next(s for s in resp.json()["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_out["params"]["timezone"] is None
    next_run_at = _parse_iso(trigger_out["next_run_at"])
    assert (next_run_at.hour, next_run_at.minute) == (7, 30)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "needle"),
    [
        ({"cron": "nope"}, "cron"),
        ({"cron": "0 0 30 2 *"}, "cron"),
        ({"cron": "0 9 * * *", "timezone": "Mars/Olympus"}, "timezone"),
        ({"daily_at": "08:00"}, "cron"),
    ],
)
async def test_enable_invalid_schedule_override_is_refused_400(db, override, needle):
    user = await _make_user(db)
    seeded_trigger_block = await _get_seeded_trigger_block(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(
        db, offered_to=[user], trigger_block=seeded_trigger_block
    )
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/automations/blueprints/{blueprint.id}/enable",
            json={"params": {str(trigger_step.id): override}},
        )
    assert resp.status_code == 400, resp.text
    assert needle in resp.text


@pytest.mark.asyncio
async def test_enabled_branch_heals_legacy_single_key_schedule_overlay(db):
    """A pre-existing instance row written
    BEFORE this module's write sites all normalized to the explicit
    two-key ``{interval_seconds, daily_at}`` shape must still be
    read correctly: the `enabled` branch's cursor recompute is the
    path that must heal it. Simulates such a row directly via the ORM
    (real pre-fix code would have written exactly this shape) rather than
    reaching for it through the API, which can no longer produce it."""
    user = await _make_user(db)
    blueprint, trigger_step, *_ = await _make_published_blueprint(db, offered_to=[user])
    assert trigger_step.params == {"interval_seconds": 3600}
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await _enable(client, blueprint.id)
        instance_id = uuid.UUID(enabled["instance_id"])

        disable_resp = await client.delete(f"/api/automations/blueprints/{blueprint.id}/enable")
        assert disable_resp.status_code == 204

        # Simulate the LEGACY single-key overlay row directly — no write
        # site in this module can produce this shape any more.
        inst_step = (
            await db.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == instance_id,
                    AutomationInstanceStep.step_id == trigger_step.id,
                )
            )
        ).scalar_one()
        inst_step.params = {"cron": "0 8 * * *"}
        await db.commit()

        before = datetime.now(UTC)
        resp = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance", json={"enabled": True}
        )
        after = datetime.now(UTC)
        assert resp.status_code == 200, resp.text
        body = resp.json()

    trigger_out = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
    next_run_at = _parse_iso(trigger_out["next_run_at"])
    # Clock-independent: rather than asserting on
    # (hour, minute) — which the UN-healed bug's `now + 3600s` (an hourly
    # cursor from the blueprint's own leaking interval_seconds) would
    # coincidentally also satisfy during the 07:00-07:01 UTC minute of any
    # given day (~1/1440 false-pass window) — recompute the EXACT expected
    # cursor from `now`, bracketed immediately before/after the request
    # (the same real clock the endpoint's own `datetime.now(UTC)` read
    # from), and assert exact equality. The `daily_at` branch of
    # `compute_next_run_at` never reads `caps`, so an empty dict is exact
    # here regardless of the seeded trigger block's real caps.
    expected_before = compute_next_run_at({"cron": "0 8 * * *"}, caps={}, from_time=before)
    expected_after = compute_next_run_at({"cron": "0 8 * * *"}, caps={}, from_time=after)
    assert expected_before == expected_after, (
        "the request straddled the daily 08:00 boundary itself — rerun; this is not the "
        "condition under test"
    )
    assert next_run_at == expected_before, (
        "re-enabling a legacy single-key ({'daily_at': ...}) instance row must recompute "
        "the DAILY cursor, not silently fall back to the blueprint's own interval_seconds"
    )


# ---------------------------------------------------------------------------
# POST /api/automations/blueprints/{id}/instance/run
#
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_instance_not_enabled_404(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/run")
    assert resp.status_code == 404
    mock_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_instance_someone_elses_404(db):
    owner = await _make_user(db)
    other = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[owner, other])
    await db.commit()

    owner_app = _make_app(owner)
    async with AsyncClient(
        transport=ASGITransport(app=owner_app), base_url="http://test"
    ) as client:
        await _enable(client, blueprint.id)

    other_app = _make_app(other)
    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(
            transport=ASGITransport(app=other_app), base_url="http://test"
        ) as client:
            resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/run")
    assert resp.status_code == 404
    mock_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_instance_on_own_private_automation_404(db):
    """The run twin of the DELETE/PATCH tests
    above. start_manual_run must never even be reached for the caller's
    own private automation via this instance-scoped surface."""
    user = await _make_user(db)
    private = await _make_private_automation_with_instance(db, user.id)
    await db.commit()
    app = _make_app(user)
    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(f"/api/automations/blueprints/{private.id}/instance/run")
    assert resp.status_code == 404, resp.text
    mock_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_instance_starts_the_callers_own_instance(db):
    """The 202 path passes the CALLER's own resolved instance_id through
    to start_manual_run — not just the blueprint id — mirroring the
    webhook receiver's own instance-scoped run (a shared blueprint's N enablers must
    each run THEIR OWN instance, never an arbitrary one)."""
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    with patch(
        "backend.api.automations.start_manual_run", AsyncMock(return_value=True)
    ) as mock_start:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            enabled = await _enable(client, blueprint.id)
            resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/run")

    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["automation_id"] == str(blueprint.id)
    assert body["status"] == "started"
    mock_start.assert_awaited_once()
    assert mock_start.call_args.args[0] == blueprint.id
    assert mock_start.call_args.kwargs["instance_id"] == uuid.UUID(enabled["instance_id"])


@pytest.mark.asyncio
async def test_run_instance_already_running_409(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    with patch("backend.api.automations.start_manual_run", AsyncMock(return_value=False)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _enable(client, blueprint.id)
            resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/run")
    assert resp.status_code == 409


# ---------------------------------------------------------------------------
# POST /api/automations/blueprints/{id}/instance/resume
#
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_instance_not_enabled_404(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/resume")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_resume_instance_someone_elses_404(db):
    owner = await _make_user(db)
    other = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[owner, other])
    await db.commit()

    owner_app = _make_app(owner)
    async with AsyncClient(
        transport=ASGITransport(app=owner_app), base_url="http://test"
    ) as client:
        await _enable(client, blueprint.id)

    other_app = _make_app(other)
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/resume")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_resume_instance_on_own_private_automation_404(db):
    """The resume twin of the DELETE/PATCH/run
    tests above. Forces the private automation's instance into
    status='error' first — a pre-fix codepath would have hit the 409 "not
    in error state" branch on a NON-error instance, which would prove
    nothing about the private-blueprint check; forcing 'error' proves the
    404 takes precedence over the status check, not merely that this
    instance happened to be unresumable for an unrelated reason."""
    user = await _make_user(db)
    private = await _make_private_automation_with_instance(db, user.id)
    instance = (
        await db.execute(
            select(AutomationInstance).where(AutomationInstance.blueprint_id == private.id)
        )
    ).scalar_one()
    instance.status = AutomationStatus.ERROR
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{private.id}/instance/resume")
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_resume_instance_not_in_error_409(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _enable(client, blueprint.id)
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/resume")
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_resume_instance_from_error_clears_error_and_recomputes_cursor(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user])
    await db.commit()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await _enable(client, blueprint.id)
        instance_id = uuid.UUID(enabled["instance_id"])

        instance = await db.get(AutomationInstance, instance_id)
        instance.status = AutomationStatus.ERROR
        instance.last_error = "boom"
        # Clear the cursor too, mirroring what a real error run leaves
        # behind — the resume must recompute it, not just flip status.
        trigger_inst_steps = (
            await db.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == instance_id
                )
            )
        ).scalars()
        for inst_step in trigger_inst_steps:
            inst_step.next_run_at = None
        await db.flush()
        await db.commit()

        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/resume")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["status"] == "active"
    assert body["last_error"] is None
    trigger_out = next(s for s in body["steps"] if s["role"] == StepRole.TRIGGER)
    assert trigger_out["next_run_at"] is not None


# ---------------------------------------------------------------------------
# list_available_blueprints() — O(1) statements regardless of N blueprints
# (was N+1 via a per-blueprint preview call; batched, mirroring the same
# discipline; every blueprint's preview counts its run persona — still one
# batched pass, write_preview_by_blueprint — and the run-persona pair check
# behind `enableable` is batched too)
# ---------------------------------------------------------------------------


async def _count_statements_for_list_blueprints(user_id: uuid.UUID) -> int:
    """Run ``list_available_blueprints(user_id)`` against a fresh session
    published via ``_current_test_session``, counting every SQL statement
    issued between clearing the log and returning (mirrors
    ``test_mcp_servers_service.py``/``test_automation_blocks_service.py``'s
    identical precedent helper)."""
    from backend.services.automation_blueprints import list_available_blueprints

    engine = create_async_engine(ASYNC_URL)
    query_log: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        query_log.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        async with engine.connect() as conn:
            await conn.begin()
            session = AsyncSession(bind=conn, expire_on_commit=False)
            token = _current_test_session.set(session)
            try:
                query_log.clear()  # only count statements from the call below
                blueprints = await list_available_blueprints(user_id)
                assert len(blueprints) > 0, "fixture bug: expected at least one blueprint"
            finally:
                _current_test_session.reset(token)
                await session.close()
                await conn.rollback()
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", _capture)
        await engine.dispose()

    return len(query_log)


@pytest.mark.asyncio
async def test_list_available_blueprints_issues_o1_statements(session_factory):
    async def _seed(n_blueprints: int) -> None:
        async with session_factory() as s:
            for i in range(n_blueprints):
                await _make_published_blueprint(
                    s, display_name=f"Blueprint {i}-{uuid.uuid4()}", offered_to=[user]
                )
            await s.commit()

    async with session_factory() as s:
        user = await _make_user(s)
        await s.commit()
        user_id = user.id

    await _seed(2)
    few_statements = await _count_statements_for_list_blueprints(user_id)

    await _seed(8)
    many_statements = await _count_statements_for_list_blueprints(user_id)

    assert many_statements == few_statements, (
        f"list_available_blueprints must not scale with N blueprints: "
        f"{few_statements} statements for a handful vs {many_statements} for more"
    )


@pytest.mark.asyncio
async def test_list_available_blueprints_with_pinned_skills_issues_o1_statements(session_factory):
    """The pre-existing O(1) guard above seeds every
    blueprint with the default `free_prompt` action block, so
    `grant_checked_skill_ids` is always empty and the grant
    check never executes — the guard was vacuous for this exact axis. This
    variant pins a DISTINCT, GRANTED library_skill to each blueprint, so
    the batched grant check (`check_skills_dispatchable_batch`) is
    actually exercised, and asserts the statement count still does not
    scale with N."""

    async def _seed_with_pinned_skills(n_blueprints: int, user: User) -> None:
        async with session_factory() as s:
            for i in range(n_blueprints):
                group, skill = await _make_group_and_skill(s)
                await _grant_group(s, user, group)
                action_block = AutomationBlock(
                    kind=AutomationBlockKind.ACTION,
                    subtype="ai_step",
                    display_name=f"Uses skill {i}",
                    config={},
                    parameter_schema={},
                    max_autonomy="read_only",
                    enabled=True,
                    source=AiStepSource.LIBRARY_SKILL,
                    source_skill_id=skill.id,
                )
                s.add(action_block)
                await s.flush()
                await _make_published_blueprint(
                    s,
                    display_name=f"Pinned Blueprint {i}-{uuid.uuid4()}",
                    action_block=action_block,
                    offered_to=[user],
                )
            await s.commit()

    async with session_factory() as s:
        user = await _make_user(s)
        await s.commit()
        user_id = user.id

    await _seed_with_pinned_skills(2, user)
    few_statements = await _count_statements_for_list_blueprints(user_id)

    await _seed_with_pinned_skills(8, user)
    many_statements = await _count_statements_for_list_blueprints(user_id)

    assert many_statements == few_statements, (
        f"list_available_blueprints' grant-axis check must not scale with the number of "
        f"DISTINCT pinned skills: {few_statements} statements for a handful vs "
        f"{many_statements} for more"
    )


@pytest.mark.asyncio
async def test_list_available_blueprints_with_ungranted_pinned_skills_issues_o1_statements(
    session_factory,
):
    """The GRANTED variant above
    seeds a `_grant_group` for every pinned skill, so `dispatchable_by_
    skill_id` is all-True and the DENIED branch — the batched
    `_unreachable_reasons_for_skills` lookup (formerly a
    per-skill group-label loop) — never runs. That is exactly the vacuity
    shape: the endpoint's O(1) guard couldn't see the half of the code
    that still scaled. This variant pins a DISTINCT, UNGRANTED
    library_skill to each blueprint instead (no `_grant_group` call), so
    every one is denied and the label lookup actually executes, and
    asserts the statement count still does not scale with N.

    Mutation-proven :
    reverting the batched label lookup to a per-skill loop turns this test
    red (many_statements > few_statements)."""

    async def _seed_with_ungranted_pinned_skills(n_blueprints: int) -> None:
        async with session_factory() as s:
            for i in range(n_blueprints):
                # Deliberately no _grant_group call — every skill below is
                # unreachable (no connection), the exact shape that drives
                # the denied-path persona-label lookup.
                group, skill = await _make_group_and_skill(s)
                action_block = AutomationBlock(
                    kind=AutomationBlockKind.ACTION,
                    subtype="ai_step",
                    display_name=f"Uses ungranted skill {i}",
                    config={},
                    parameter_schema={},
                    max_autonomy="read_only",
                    enabled=True,
                    source=AiStepSource.LIBRARY_SKILL,
                    source_skill_id=skill.id,
                )
                s.add(action_block)
                await s.flush()
                await _make_published_blueprint(
                    s,
                    display_name=f"Ungranted Pinned Blueprint {i}-{uuid.uuid4()}",
                    action_block=action_block,
                    offered_to=[user],
                )
            await s.commit()

    async with session_factory() as s:
        user = await _make_user(s)
        await s.commit()
        user_id = user.id

    await _seed_with_ungranted_pinned_skills(2)
    few_statements = await _count_statements_for_list_blueprints(user_id)

    await _seed_with_ungranted_pinned_skills(8)
    many_statements = await _count_statements_for_list_blueprints(user_id)

    assert many_statements == few_statements, (
        f"list_available_blueprints' DENIED-path group-label lookup must not scale with "
        f"the number of DISTINCT ungranted pinned skills: {few_statements} statements for "
        f"a handful vs {many_statements} for more"
    )


# ---------------------------------------------------------------------------
# Security profiles
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_callers_security_profile_never_blocks_enable(db):
    """Decision 2026-09-24: a profile restricts servers and tools,
    never a skill. The caller is connected to the persona offering the
    pinned skill and their profile denies every server — enabling still
    succeeds (the profile applies per tool call inside each run), and the
    listing says it is enableable."""
    from backend.tests.fixtures.security_profiles import assign_profile

    user = await _make_user(db)
    group, skill = await _make_group_and_skill(db)
    await _grant_group(db, user, group)
    await assign_profile(db, user.id, name="Contractors", restrict_servers=True)
    action_block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Uses secret skill",
        config={},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.LIBRARY_SKILL,
        source_skill_id=skill.id,
    )
    db.add(action_block)
    await db.flush()
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], action_block=action_block, offered_by=group
    )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/api/automations/blueprints")
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert resp.status_code == 200, resp.text
    [row] = [b for b in listing.json() if b["id"] == str(blueprint.id)]
    assert row["enableable"] is True
    assert row["enableable_reason"] is None


# ---------------------------------------------------------------------------
# Personas govern automations: a user sees and may enable only
# a blueprint a persona they are connected to (and may use) offers.
# ---------------------------------------------------------------------------

_NOT_OFFERED = "none of your personas offers this automation"


async def _listed_ids(user: User) -> set[uuid.UUID]:
    from backend.services.automation_blueprints import list_available_blueprints

    return {b.id for b in await list_available_blueprints(user.id)}


@pytest.mark.asyncio
async def test_listing_shows_only_blueprints_a_connected_persona_offers(db):
    """Service level: offered via a connected persona -> listed; offered
    only via a persona the caller is NOT connected to -> hidden; offered by
    nobody -> hidden."""
    user = await _make_user(db)
    stranger = await _make_user(db)
    offered, *_ = await _make_published_blueprint(db, display_name="Offered", offered_to=[user])
    elsewhere, *_ = await _make_published_blueprint(
        db, display_name="Elsewhere", offered_to=[stranger]
    )
    await _make_published_blueprint(db, display_name="Unattached")

    assert await _listed_ids(user) == {offered.id}
    assert await _listed_ids(stranger) == {elsewhere.id}


@pytest.mark.asyncio
async def test_listing_over_http_shows_only_connected_offers(db):
    user = await _make_user(db)
    offered, *_ = await _make_published_blueprint(db, display_name="Offered", offered_to=[user])
    await _make_published_blueprint(db, display_name="Unattached")
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/automations/blueprints")
    assert resp.status_code == 200, resp.text
    [row] = resp.json()
    assert row["id"] == str(offered.id)
    assert row["enableable"] is True
    assert row["enableable_reason"] is None


@pytest.mark.asyncio
async def test_a_disabled_offering_persona_neither_lists_nor_enables(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db)
    persona = await offer_blueprint(db, blueprint.id, user.id)
    persona.enabled = False
    await db.commit()

    assert await _listed_ids(user) == set()
    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert resp.status_code == 409, resp.text
    assert _NOT_OFFERED in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_enable_refused_until_a_persona_is_connected_then_succeeds(db):
    """HTTP: 409 naming the rule (never a skill) while no connected persona
    offers the blueprint; enabling works as soon as one does."""
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, display_name="Digest")
    persona = await offer_blueprint(db, blueprint.id)  # offered, but user not connected
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail == (
            "None of your personas offers this automation. Ask your administrator to "
            "connect you to a persona that offers it, then try enabling it again."
        )
        assert "skill" not in detail.lower()
        assert (await client.get("/api/automations/blueprints")).json() == []

        await connect(db, user.id, persona.id)
        await db.commit()
        listed = (await client.get("/api/automations/blueprints")).json()
        assert [row["id"] for row in listed] == [str(blueprint.id)]
        enabled = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert enabled.status_code == 200, enabled.text


@pytest.mark.asyncio
async def test_persona_rule_is_checked_before_the_pinned_skill(db):
    """Check order: the persona rule refuses first (its message names no
    skill); once a connected persona offers the blueprint, the existing
    pinned-skill check still refuses an unreachable skill."""
    user = await _make_user(db)
    _skill_persona, skill = await _make_group_and_skill(db)  # user NOT connected to it
    action_block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Uses secret skill",
        config={},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.LIBRARY_SKILL,
        source_skill_id=skill.id,
    )
    db.add(action_block)
    await db.flush()
    blueprint, *_ = await _make_published_blueprint(db, action_block=action_block)
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert first.status_code == 409, first.text
        assert _NOT_OFFERED in first.json()["detail"].lower()
        assert "skill" not in first.json()["detail"].lower()

        await offer_blueprint(db, blueprint.id, user.id)
        await db.commit()
        second = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
    assert second.status_code == 409, second.text
    assert "uses a skill" in second.json()["detail"]
    assert skill.name not in second.text


@pytest.mark.asyncio
async def test_own_instance_stays_listed_after_disconnect_as_no_longer_offered(db):
    """The listing's second half: an instance the caller already has keeps
    its blueprint visible (and its detail readable) after the offering
    persona is disconnected — flagged not enableable, with the rule as the
    reason. A caller without an instance no longer sees it at all."""
    from backend.db.models.personas import UserPersona

    user = await _make_user(db)
    other = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db, offered_to=[user, other])
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert enabled.status_code == 200, enabled.text

        await db.execute(sa.delete(UserPersona).where(UserPersona.user_id.in_([user.id, other.id])))
        await db.commit()

        [row] = (await client.get("/api/automations/blueprints")).json()
        detail = await client.get(f"/api/automations/blueprints/{blueprint.id}/instance")
    assert row["id"] == str(blueprint.id)
    assert row["enabled_for_me"] is True
    assert row["enableable"] is False
    assert row["enableable_reason"] == _NOT_OFFERED
    assert detail.status_code == 200, detail.text
    assert await _listed_ids(other) == set()


# ---------------------------------------------------------------------------
# Re-activating an existing instance (PATCH
# `enabled: true`, resume) applies enable's two reachability rules too.
# ---------------------------------------------------------------------------


async def _disconnect_all(db: AsyncSession, user: User) -> None:
    from backend.db.models.personas import UserPersona

    await db.execute(sa.delete(UserPersona).where(UserPersona.user_id == user.id))
    await db.commit()


async def _pinned_skill_blueprint(
    db: AsyncSession, user: User
) -> tuple[Automation, Persona, Skill, Persona]:
    """A blueprint whose ai_step pins a skill; *user* is offered the
    blueprint (one persona, which — the persona the step runs as
    also offers the skill) and reaches the skill through another
    persona too. Returns (blueprint, skill persona, skill, blueprint
    persona)."""
    skill_persona, skill = await _make_group_and_skill(db)
    await _grant_group(db, user, skill_persona)
    action_block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Uses pinned skill",
        config={},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.LIBRARY_SKILL,
        source_skill_id=skill.id,
    )
    db.add(action_block)
    await db.flush()
    blueprint, *_ = await _make_published_blueprint(
        db, offered_to=[user], action_block=action_block
    )
    blueprint_persona_id = (
        await db.execute(
            select(PersonaAutomation.persona_id).where(
                PersonaAutomation.automation_id == blueprint.id
            )
        )
    ).scalar_one()
    await offer_skill(db, blueprint_persona_id, skill.id)
    await db.commit()
    return blueprint, skill_persona, skill, await db.get(Persona, blueprint_persona_id)


async def _enable_then_disable(client: AsyncClient, blueprint_id) -> None:
    enabled = await client.post(f"/api/automations/blueprints/{blueprint_id}/enable", json={})
    assert enabled.status_code == 200, enabled.text
    disabled = await client.delete(f"/api/automations/blueprints/{blueprint_id}/enable")
    assert disabled.status_code == 204, disabled.text


async def _put_instance_in_error(db: AsyncSession, blueprint_id, user: User) -> None:
    await db.execute(
        sa.update(AutomationInstance)
        .where(
            AutomationInstance.blueprint_id == blueprint_id,
            AutomationInstance.user_id == user.id,
        )
        .values(status=AutomationStatus.ERROR, last_error="boom")
    )
    await db.commit()


async def _instance_row(db: AsyncSession, blueprint_id, user: User):
    """``(enabled, status)`` read as columns — fresh, never an identity-map
    object the service may have left expired."""
    return (
        await db.execute(
            select(AutomationInstance.enabled, AutomationInstance.status).where(
                AutomationInstance.blueprint_id == blueprint_id,
                AutomationInstance.user_id == user.id,
            )
        )
    ).one()


@pytest.mark.asyncio
async def test_patch_reenable_refused_once_no_persona_offers_it_then_allowed_on_reconnect(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db)
    persona = await offer_blueprint(db, blueprint.id, user.id)
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _enable_then_disable(client, blueprint.id)
        await _disconnect_all(db, user)
        refused = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance", json={"enabled": True}
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == NOT_OFFERED_ENABLE_MESSAGE
        assert (await _instance_row(db, blueprint.id, user)).enabled is False

        await connect(db, user.id, persona.id)
        await db.commit()
        allowed = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance", json={"enabled": True}
        )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["status"] == AutomationStatus.ACTIVE


@pytest.mark.asyncio
async def test_patch_reenable_refused_once_the_pinned_skill_is_unreachable(db):
    user = await _make_user(db)
    blueprint, skill_persona, skill, blueprint_persona = await _pinned_skill_blueprint(db, user)

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _enable_then_disable(client, blueprint.id)
        from backend.db.models.personas import UserPersona

        await db.execute(
            sa.delete(UserPersona).where(
                UserPersona.user_id == user.id, UserPersona.persona_id == skill_persona.id
            )
        )
        # ... and the blueprint's persona stops offering it: no connected
        # persona offers the skill any more.
        await db.execute(
            sa.delete(PersonaSkill).where(
                PersonaSkill.persona_id == blueprint_persona.id, PersonaSkill.skill_id == skill.id
            )
        )
        await db.commit()
        refused = await client.patch(
            f"/api/automations/blueprints/{blueprint.id}/instance", json={"enabled": True}
        )
    assert refused.status_code == 409, refused.text
    assert "uses a skill" in refused.json()["detail"]
    assert skill.name not in refused.text
    assert (await _instance_row(db, blueprint.id, user)).enabled is False


@pytest.mark.asyncio
async def test_resume_refused_once_no_persona_offers_it_then_allowed_on_reconnect(db):
    user = await _make_user(db)
    blueprint, *_ = await _make_published_blueprint(db)
    persona = await offer_blueprint(db, blueprint.id, user.id)
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert enabled.status_code == 200, enabled.text
        await _put_instance_in_error(db, blueprint.id, user)
        await _disconnect_all(db, user)

        refused = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/resume")
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == NOT_OFFERED_ENABLE_MESSAGE
        assert (await _instance_row(db, blueprint.id, user)).status == AutomationStatus.ERROR

        await connect(db, user.id, persona.id)
        await db.commit()
        resumed = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/resume")
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == AutomationStatus.ACTIVE


@pytest.mark.asyncio
async def test_resume_refused_once_the_pinned_skill_is_unreachable(db):
    user = await _make_user(db)
    blueprint, skill_persona, skill, blueprint_persona = await _pinned_skill_blueprint(db, user)

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enabled = await client.post(f"/api/automations/blueprints/{blueprint.id}/enable", json={})
        assert enabled.status_code == 200, enabled.text
        await _put_instance_in_error(db, blueprint.id, user)
        from backend.db.models.personas import UserPersona

        await db.execute(
            sa.delete(UserPersona).where(
                UserPersona.user_id == user.id, UserPersona.persona_id == skill_persona.id
            )
        )
        # ... and the blueprint's persona stops offering it: no connected
        # persona offers the skill any more.
        await db.execute(
            sa.delete(PersonaSkill).where(
                PersonaSkill.persona_id == blueprint_persona.id, PersonaSkill.skill_id == skill.id
            )
        )
        await db.commit()
        refused = await client.post(f"/api/automations/blueprints/{blueprint.id}/instance/resume")
    assert refused.status_code == 409, refused.text
    assert "uses a skill" in refused.json()["detail"]
    assert skill.name not in refused.text
    assert (await _instance_row(db, blueprint.id, user)).status == AutomationStatus.ERROR
