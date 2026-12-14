"""Integration tests for PER-TRIGGER webhook credentials
(a blueprint or automation may declare several webhook triggers).

Before this change, ``enable_blueprint`` minted an inbound webhook credential
only for the FIRST trigger step it found
(``next((s for s in steps if s.role == TRIGGER), None)``); a blueprint
declaring a SECOND ``trigger/webhook`` step got no credential for it at all
— that trigger could never fire, silently. Symmetrically,
``save_blueprint_graph``'s admin add-trigger path and the private
``save_automation_graph`` path both capped a single save at minting at most
ONE new webhook-trigger credential. This file proves the fix: every
``trigger/webhook`` step now mints its OWN row, on enable (shared +
private), on an admin add-trigger save (all newly-added webhook triggers in
one save, not one), each independently rotatable, and removal still
cascades PER STEP.

Reuses plain helper functions (never fixtures — see the precedent set by
``test_automation_engine_concurrency.py`` importing from
``test_automation_engine_swap.py``) from three sibling files rather than
re-deriving ~1000 lines of app/user/blueprint scaffolding:

  - ``test_automation_blueprints_admin_api.py`` — the admin blueprint-
    authoring surface (``_make_admin_user``, ``_make_blueprint``,
    ``_make_full_block_set``, ``_make_trigger_webhook_block``,
    ``_publish_and_enable``, ``_graph_save_body``, its own ``_make_app``
    (aliased ``_make_admin_app``), ``_drain_background_tasks``).
  - ``test_automation_webhooks.py`` — the real, committed inbound-webhook-
    route + rotate-route harness (``_patched_supervisor``,
    ``_drain_background_tasks`` (aliased ``_drain_webhook_tasks``),
    ``_webhook_app``, ``_webhook_app_for_user``, ``_rotate_app``,
    ``_make_committed_user``).

Each test group below defines its OWN small ``seeded_tenant_config``/
``session_factory``/``db`` fixtures (cheap, self-contained) rather than
importing autouse fixtures across files — importing a plain helper
FUNCTION is safe regardless of which module defines it; relying on an
imported AUTOUSE FIXTURE to silently attach itself to this file's test
collection is not a pattern any sibling file in this suite uses, so this
file doesn't either.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.jwt import get_current_user
from backend.constants import CONFIRM_FLAG_TRIGGER_WEBHOOK_ADDITION, CONFIRM_REQUIRED_CODE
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
from backend.services._automations_engine import claim_due_instance_trigger_steps
from backend.tests.fixtures.persona_access import offer_blueprint
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_automation_blueprints_admin_api import (
    _drain_background_tasks as _drain_admin_tasks,
)
from backend.tests.integration.test_automation_blueprints_admin_api import (
    _graph_save_body,
    _make_admin_user,
    _make_blueprint,
    _make_full_block_set,
    _make_trigger_webhook_block,
    _publish_and_enable,
)
from backend.tests.integration.test_automation_blueprints_admin_api import (
    _make_app as _make_admin_app,
)
from backend.tests.integration.test_automation_webhooks import (
    _drain_background_tasks as _drain_webhook_tasks,
)
from backend.tests.integration.test_automation_webhooks import (
    _make_committed_user,
    _patched_supervisor,
    _rotate_app,
    _webhook_app,
    _webhook_app_for_user,
)

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture(scope="module", autouse=True)
def seeded_tenant_config(_clean_slate):
    """A public_url is required for mint_trigger_webhook's URL-building
    (``get_public_url`` raises otherwise) — mirrors every sibling file's
    fixture of the same name/shape."""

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
    """Rolled-back transactional session — mirrors every sibling file's
    ``db`` fixture."""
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
    """A fresh-engine sessionmaker for REAL, COMMITTED reads/writes — needed
    by every test that hits the inbound webhook route (its run executes in
    a detached background task against its OWN session, which cannot see
    an uncommitted row in the transactional ``db`` fixture's connection)."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _make_app(user: User):
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    return app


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


# ---------------------------------------------------------------------------
# Two-independent-chain blueprint builders — each trigger step roots its OWN
# action -> delivery chain (avoids the structural fan-in/output_key
# requirement a shared downstream action step would otherwise impose, and
# mirrors how two genuinely unrelated webhook integrations would compose in
# practice: "either this GitHub webhook or this Slack webhook kicks off its
# own independent workflow").
# ---------------------------------------------------------------------------


async def _make_webhook_trigger_block(
    db: AsyncSession, *, auth_type: str = "token"
) -> AutomationBlock:
    block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="webhook",
        display_name="Webhook Trigger",
        config={"auth_type": auth_type},
        parameter_schema={},
        enabled=True,
    )
    db.add(block)
    await db.flush()
    return block


async def _make_two_chain_webhook_blueprint(
    db: AsyncSession,
    *,
    user_id: uuid.UUID | None,
    published: bool = True,
    ai_prompt_template_a: str = "Chain A: {webhook_payload}",
    ai_prompt_template_b: str = "Chain B: {webhook_payload}",
) -> tuple[Automation, AutomationStep, AutomationStep]:
    """Build an ``Automation`` (shared, ``user_id=None``, when *user_id* is
    None; private otherwise) with TWO independent
    ``trigger/webhook -> ai_step -> delivery/chat`` chains, edges included.
    Returns ``(automation, trigger_step_a, trigger_step_b)``. NO instance —
    the caller enables it (shared) or seeds one directly (private)."""
    webhook_block = await _make_webhook_trigger_block(db)
    delivery_block = (
        (
            await db.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                    AutomationBlock.subtype == "chat",
                    AutomationBlock.enabled == True,  # noqa: E712
                )
            )
        )
        .scalars()
        .first()
    )
    if delivery_block is None:
        delivery_block = AutomationBlock(
            kind=AutomationBlockKind.DELIVERY,
            subtype="chat",
            display_name="Chat",
            enabled=True,
        )
        db.add(delivery_block)
        await db.flush()

    automation = Automation(
        user_id=user_id, display_name="Two-webhook-trigger automation", published=published
    )
    db.add(automation)
    await db.flush()

    trigger_steps = []
    for idx, prompt in enumerate((ai_prompt_template_a, ai_prompt_template_b)):
        ai_block = AutomationBlock(
            kind=AutomationBlockKind.ACTION,
            subtype="ai_step",
            display_name=f"Chain {idx} AI Step",
            config={"prompt_template": prompt},
            parameter_schema={},
            max_autonomy="read_only",
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        db.add(ai_block)
        await db.flush()

        trigger_step = AutomationStep(
            automation_id=automation.id,
            block_id=webhook_block.id,
            role=StepRole.TRIGGER,
            position=idx,
            params={},
        )
        db.add(trigger_step)
        action_step = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=idx,
            params={},
        )
        db.add(action_step)
        delivery_step = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=idx,
            params={},
        )
        db.add(delivery_step)
        await db.flush()

        db.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=trigger_step.id,
                to_step_id=action_step.id,
            )
        )
        db.add(
            AutomationEdge(
                automation_id=automation.id,
                from_step_id=action_step.id,
                to_step_id=delivery_step.id,
            )
        )
        trigger_steps.append(trigger_step)

    await db.flush()
    return automation, trigger_steps[0], trigger_steps[1]


async def _seed_instance_for_private_automation(
    db: AsyncSession, automation: Automation, user_id: uuid.UUID
) -> AutomationInstance:
    """Mirrors what ``create_automation``/``save_automation_graph`` would
    have produced: one instance + one instance-step per blueprint step."""
    instance = AutomationInstance(
        blueprint_id=automation.id,
        user_id=user_id,
        enabled=True,
        status=AutomationStatus.ACTIVE,
    )
    db.add(instance)
    await db.flush()
    result = await db.execute(
        select(AutomationStep).where(AutomationStep.automation_id == automation.id)
    )
    for step in result.scalars().all():
        db.add(
            AutomationInstanceStep(
                instance_id=instance.id,
                step_id=step.id,
                params=step.params,
                next_run_at=None,
            )
        )
    await db.flush()
    return instance


# ===========================================================================
# 1. enable_blueprint mints ONE credential PER trigger/webhook step
# ===========================================================================


@pytest.mark.asyncio
async def test_enable_two_webhook_triggers_mints_two_rows_and_webhooks_list(db):
    """Two ``trigger/webhook`` steps -> enabling mints TWO
    ``automation_trigger_webhooks`` rows (one per step, both stamped with
    THIS instance's id) — not one, the earlier defect. The response's
    ``webhooks`` list carries both, each with its own secret (a one-time
    reveal for every row minted by this call, not just the first)."""
    user = await _make_user(db)
    automation, trigger_a, trigger_b = await _make_two_chain_webhook_blueprint(db, user_id=None)
    await offer_blueprint(db, automation.id, user.id)
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{automation.id}/enable", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()

    webhooks = body["webhooks"]
    assert len(webhooks) == 2, f"expected 2 minted webhook credentials, got {webhooks}"
    step_ids_in_response = {w["step_id"] for w in webhooks}
    assert step_ids_in_response == {str(trigger_a.id), str(trigger_b.id)}
    for w in webhooks:
        assert w["secret"] is not None, "every NEWLY MINTED row's secret must be revealed"
        assert w["auth_mode"] == "token"
        assert w["url"].startswith("https://collhive.test/api/automations/webhooks/")
    urls = {w["url"] for w in webhooks}
    assert len(urls) == 2, "each credential must have its own distinct URL"
    secrets = {w["secret"] for w in webhooks}
    assert len(secrets) == 2, "each credential must have its own distinct secret"
    assert "webhook_url" not in body, "the compat singular fields are retired (UI change)"
    assert "webhook_secret" not in body
    assert "webhook_auth_type" not in body
    assert "webhook_signature_header" not in body

    # And the DB genuinely holds two distinct rows for two distinct steps.
    rows = (
        (
            await db.execute(
                select(AutomationTriggerWebhook).where(
                    AutomationTriggerWebhook.automation_id == automation.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 2
    assert {r.step_id for r in rows} == {trigger_a.id, trigger_b.id}
    assert len({r.webhook_id for r in rows}) == 2


@pytest.mark.asyncio
async def test_private_automation_get_and_list_show_both_webhooks_no_secrets(db):
    """For a PRIVATE automation (the shape ``GET /api/automations`` and
    ``GET /api/automations/{id}`` actually read — a shared blueprint's
    instance is never visible there; see ``load_automation_owned_by``),
    a subsequent GET/LIST (no mint happening) shows BOTH credentials in
    ``webhooks``, url/auth_mode populated, secret always None — never just
    the first one silently dropping the second."""
    from backend.services._automations_shared import mint_trigger_webhook

    user = await _make_user(db)
    automation, trigger_a, trigger_b = await _make_two_chain_webhook_blueprint(
        db, user_id=user.id, published=False
    )
    instance = await _seed_instance_for_private_automation(db, automation, user.id)
    for step in (trigger_a, trigger_b):
        await mint_trigger_webhook(
            db,
            automation.id,
            step.id,
            await db.get(AutomationBlock, step.block_id),
            instance_id=instance.id,
        )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        list_resp = await client.get("/api/automations")
        get_resp = await client.get(f"/api/automations/{automation.id}")
    assert list_resp.status_code == 200, list_resp.text
    assert get_resp.status_code == 200, get_resp.text

    for body in (
        next(a for a in list_resp.json() if a["id"] == str(automation.id)),
        get_resp.json(),
    ):
        webhooks = body["webhooks"]
        assert len(webhooks) == 2
        assert {w["step_id"] for w in webhooks} == {str(trigger_a.id), str(trigger_b.id)}
        assert all(w["secret"] is None for w in webhooks), "GET/LIST must never echo a secret"
        assert all(w["url"] for w in webhooks)


@pytest.mark.asyncio
async def test_get_instance_shows_webhooks_list_secret_always_null(db):
    """The read surface the UI half needs — recorded as a gap
     (only the enable/rotate MINT responses ever carried
     ``AutomationOut.webhooks`` for a shared blueprint's instance) and
     closed once ``GET /api/automations/blueprints/{id}/instance`` landed.
    Enable a two-webhook-trigger
     blueprint, discard the mint response, and confirm a FRESH GET on this
     route still shows both credentials — url/auth_mode populated, secret
     always ``None`` (a plain read never re-reveals one)."""
    user = await _make_user(db)
    automation, trigger_a, trigger_b = await _make_two_chain_webhook_blueprint(db, user_id=None)
    await offer_blueprint(db, automation.id, user.id)
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{automation.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text

        get_resp = await client.get(f"/api/automations/blueprints/{automation.id}/instance")
    assert get_resp.status_code == 200, get_resp.text
    webhooks = get_resp.json()["webhooks"]
    assert len(webhooks) == 2, (
        f"both webhook-trigger steps' credentials must be shown, got {webhooks}"
    )
    assert {w["step_id"] for w in webhooks} == {str(trigger_a.id), str(trigger_b.id)}
    assert all(w["secret"] is None for w in webhooks), (
        "GET .../instance must never reveal a secret — only enable/rotate do"
    )
    assert all(w["url"] for w in webhooks)


@pytest.mark.asyncio
async def test_patch_instance_response_includes_webhooks_list(db):
    """``update_instance`` used to build its
    ``AutomationOut`` without ``webhooks=`` at all, so a PATCH response
    (e.g. Pause/Resume from the instance view) carried an EMPTY list
    regardless of how many webhook-trigger credentials the instance
    actually owns — collapsing the frontend's Webhook credentials section
    to its empty state on every toggle. Enable a two-webhook-trigger
    blueprint, PATCH the instance (disable it), and assert the response
    still shows both credentials (secret always None — a PATCH response
    mints nothing)."""
    user = await _make_user(db)
    automation, trigger_a, trigger_b = await _make_two_chain_webhook_blueprint(db, user_id=None)
    await offer_blueprint(db, automation.id, user.id)
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{automation.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text

        patch_resp = await client.patch(
            f"/api/automations/blueprints/{automation.id}/instance", json={"enabled": False}
        )
    assert patch_resp.status_code == 200, patch_resp.text
    webhooks = patch_resp.json()["webhooks"]
    assert len(webhooks) == 2, f"PATCH must not silently drop the webhooks list, got {webhooks}"
    assert {w["step_id"] for w in webhooks} == {str(trigger_a.id), str(trigger_b.id)}
    assert all(w["secret"] is None for w in webhooks)


@pytest.mark.asyncio
async def test_resume_instance_response_includes_webhooks_list(db):
    """``resume_instance`` had the identical gap as
    ``update_instance`` above — a resume-from-error response's
    ``webhooks`` was always ``[]``. Force the instance into
    ``status='error'`` directly (mirrors how a real run failure would
    leave it — no need to drive an actual failing run for this), resume
    it over the real route, and assert the response still shows both
    credentials."""
    user = await _make_user(db)
    automation, trigger_a, trigger_b = await _make_two_chain_webhook_blueprint(db, user_id=None)
    await offer_blueprint(db, automation.id, user.id)
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{automation.id}/enable", json={}
        )
        assert enable_resp.status_code == 200, enable_resp.text

    instance = (
        await db.execute(
            select(AutomationInstance).where(
                AutomationInstance.blueprint_id == automation.id,
                AutomationInstance.user_id == user.id,
            )
        )
    ).scalar_one()
    instance.status = AutomationStatus.ERROR
    instance.last_error = "simulated failure for this test"
    await db.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resume_resp = await client.post(
            f"/api/automations/blueprints/{automation.id}/instance/resume"
        )
    assert resume_resp.status_code == 200, resume_resp.text
    webhooks = resume_resp.json()["webhooks"]
    assert len(webhooks) == 2, f"resume must not silently drop the webhooks list, got {webhooks}"
    assert {w["step_id"] for w in webhooks} == {str(trigger_a.id), str(trigger_b.id)}
    assert all(w["secret"] is None for w in webhooks)


# ===========================================================================
# 2. Real end-to-end: both webhooks fire at the inbound route, and rotate
#    independently — the OTHER credential is unaffected.
# ===========================================================================


@pytest.mark.asyncio
async def test_two_webhook_triggers_both_fire_and_rotate_independently(session_factory):
    user = await _make_committed_user(session_factory)

    async with session_factory() as s:
        automation, trigger_a, trigger_b = await _make_two_chain_webhook_blueprint(s, user_id=None)
        await offer_blueprint(s, automation.id, user.id)
        await s.commit()
        automation_id, trigger_a_id, trigger_b_id = automation.id, trigger_a.id, trigger_b.id

    app = _webhook_app_for_user(session_factory, user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{automation_id}/enable", json={}
        )
    assert enable_resp.status_code == 200, enable_resp.text
    webhooks = {w["step_id"]: w for w in enable_resp.json()["webhooks"]}
    assert set(webhooks) == {str(trigger_a_id), str(trigger_b_id)}

    webhook_id_a = webhooks[str(trigger_a_id)]["url"].rsplit("/", 1)[-1]
    secret_a = webhooks[str(trigger_a_id)]["secret"]
    webhook_id_b = webhooks[str(trigger_b_id)]["url"].rsplit("/", 1)[-1]
    secret_b = webhooks[str(trigger_b_id)]["secret"]
    assert webhook_id_a != webhook_id_b

    # --- both accepted at the inbound route, independently -----------------
    # Each run is dispatched in a detached background task and BOTH triggers
    # share ONE per-INSTANCE advisory lock (unaffected — see
    # ARCHITECTURE.md's automations section on the lock's grain) — firing
    # both requests back-to-back would race that lock and non-deterministically
    # skip the second run as "already running elsewhere". Draining between
    # the two calls lets A's run finish (and release the lock) before B
    # fires, so both are independently and deterministically ACCEPTED
    # (202) *and* actually run, which also proves the second trigger does not
    # dispatch into a black hole.
    fire_app = _webhook_app(session_factory)
    patcher, mock_sup = _patched_supervisor(result_response="handled")
    with patcher:
        async with AsyncClient(
            transport=ASGITransport(app=fire_app), base_url="http://test"
        ) as client:
            resp_a = await client.post(
                f"/api/automations/webhooks/{webhook_id_a}",
                headers={"X-Webhook-Secret": secret_a},
                json={},
            )
        await _drain_webhook_tasks()
        async with AsyncClient(
            transport=ASGITransport(app=fire_app), base_url="http://test"
        ) as client:
            resp_b = await client.post(
                f"/api/automations/webhooks/{webhook_id_b}",
                headers={"X-Webhook-Secret": secret_b},
                json={},
            )
        await _drain_webhook_tasks()
    assert resp_a.status_code == 202, resp_a.text
    assert resp_b.status_code == 202, resp_b.text
    assert mock_sup.run.await_count == 2, (
        "both independently-rooted trigger steps must actually run, not just "
        "get accepted — the second must not silently no-op on the first's lock"
    )

    # --- rotate WITHOUT step_id is 409 (ambiguous) once 2 rows exist -------
    rotate_app = _rotate_app(user)
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        ambiguous_resp = await client.post(
            f"/api/automations/blueprints/{automation_id}/instance/webhook/rotate"
        )
    assert ambiguous_resp.status_code == 409, ambiguous_resp.text
    detail = ambiguous_resp.json()["detail"]
    assert detail["code"] == "webhook_step_id_required"
    assert set(detail["step_ids"]) == {str(trigger_a_id), str(trigger_b_id)}

    # --- rotate trigger_a ONLY (step_id given) — trigger_b unaffected ------
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        rotate_resp = await client.post(
            f"/api/automations/blueprints/{automation_id}/instance/webhook/rotate",
            params={"step_id": str(trigger_a_id)},
        )
    assert rotate_resp.status_code == 200, rotate_resp.text
    rotated = {w["step_id"]: w for w in rotate_resp.json()["webhooks"]}
    new_secret_a = rotated[str(trigger_a_id)]["secret"]
    assert new_secret_a is not None
    assert new_secret_a != secret_a
    assert rotated[str(trigger_b_id)]["secret"] is None, (
        "rotating trigger_a must not reveal (or touch) trigger_b's secret"
    )

    # --- proof at the inbound route: A's OLD secret is dead, A's NEW secret
    # works, and B's secret (never rotated) still works unchanged ----------
    patcher2, mock_sup2 = _patched_supervisor(result_response="handled again")
    with patcher2:
        async with AsyncClient(
            transport=ASGITransport(app=fire_app), base_url="http://test"
        ) as client:
            old_a_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id_a}",
                headers={"X-Webhook-Secret": secret_a},
                json={},
            )
            new_a_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id_a}",
                headers={"X-Webhook-Secret": new_secret_a},
                json={},
            )
            still_b_resp = await client.post(
                f"/api/automations/webhooks/{webhook_id_b}",
                headers={"X-Webhook-Secret": secret_b},
                json={},
            )
        await _drain_webhook_tasks()
    assert old_a_resp.status_code == 401, "trigger_a's OLD secret must be dead after rotation"
    assert new_a_resp.status_code == 202, new_a_resp.text
    assert still_b_resp.status_code == 202, (
        f"trigger_b's original secret must still work — rotating A must not affect B, "
        f"got {still_b_resp.status_code}: {still_b_resp.text}"
    )


@pytest.mark.asyncio
async def test_rotate_instance_scope_isolates_other_enablers_credentials(session_factory):
    """``rotate_instance_webhook_secret``'s
    lookup dropped the extra ``step_id.in_(webhook_trigger_step_ids)``
    filter as redundant (an
    ``automation_trigger_webhooks`` row is only ever minted for a
    ``trigger/webhook`` step, so filtering by instance_id alone already
    scopes correctly) and now keys purely on ``instance_id``. This locks
    in that the widened scope genuinely cannot reach ANOTHER enabler's
    row: two independent enablers of the SAME shared two-webhook-trigger
    blueprint, each with their own 2 credentials; rotating user2's must
    leave every one of user1's byte-for-byte untouched."""
    user1 = await _make_committed_user(session_factory)
    user2 = await _make_committed_user(session_factory)
    async with session_factory() as s:
        automation, _trigger_a, _trigger_b = await _make_two_chain_webhook_blueprint(
            s, user_id=None
        )
        await offer_blueprint(s, automation.id, user1.id, user2.id)
        await s.commit()
        automation_id = automation.id

    app1 = _webhook_app_for_user(session_factory, user1)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client:
        enable1 = await client.post(f"/api/automations/blueprints/{automation_id}/enable", json={})
    assert enable1.status_code == 200, enable1.text
    user1_instance_id = enable1.json()["instance_id"]

    app2 = _webhook_app_for_user(session_factory, user2)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
        enable2 = await client.post(f"/api/automations/blueprints/{automation_id}/enable", json={})
    assert enable2.status_code == 200, enable2.text
    step_to_rotate = enable2.json()["webhooks"][0]["step_id"]

    async with session_factory() as s:
        rows_before = (
            (
                await s.execute(
                    select(AutomationTriggerWebhook).where(
                        AutomationTriggerWebhook.automation_id == automation_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows_before) == 4, "2 enablers x 2 webhook-trigger steps each = 4 rows"
    user1_hashes_before = {
        r.id: r.secret_hash for r in rows_before if str(r.instance_id) == user1_instance_id
    }
    assert len(user1_hashes_before) == 2

    rotate_app2 = _rotate_app(user2)
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app2), base_url="http://test"
    ) as client:
        rotate_resp = await client.post(
            f"/api/automations/blueprints/{automation_id}/instance/webhook/rotate",
            params={"step_id": step_to_rotate},
        )
    assert rotate_resp.status_code == 200, rotate_resp.text

    async with session_factory() as s:
        rows_after = (
            (
                await s.execute(
                    select(AutomationTriggerWebhook).where(
                        AutomationTriggerWebhook.automation_id == automation_id
                    )
                )
            )
            .scalars()
            .all()
        )
    user1_hashes_after = {r.id: r.secret_hash for r in rows_after if r.id in user1_hashes_before}
    assert user1_hashes_after == user1_hashes_before, (
        "rotating user2's credential must not change any of user1's secret_hash values — "
        "the widened instance_id-only scope must not reach across enablers"
    )


# ===========================================================================
# 2b. A save/enable/rotate response's `webhooks`
#     list must be ordered EXACTLY like a subsequent GET's, including when
#     two trigger steps share the same `position` (a real, reachable
#     shape — nothing requires distinct positions).
# ===========================================================================


async def _save_two_webhook_trigger_automation(
    db: AsyncSession,
    user: User,
    *,
    position_a: int,
    position_b: int,
    submit_b_first: bool,
) -> tuple[str, str, str, dict]:
    """Build a brand-new private automation (direct ORM shell, no steps
    yet) and save a graph with TWO NEW independent
    trigger(webhook) -> action -> delivery chains in ONE PUT, at the given
    *position_a*/*position_b* — optionally submitting trigger B's step
    BEFORE trigger A's in the request body's own step list, to reproduce
    a bug (the pre-fix code ordered the response's
    ``webhooks`` list by PAYLOAD order, not position). Returns
    ``(automation_id, trig_a_id, trig_b_id, put_response_json,
    get_response_json)`` — five values, not four (both callers already
    unpack all five; this docstring just used to undercount them)."""
    automation = Automation(user_id=user.id, display_name="Two webhook triggers, ordering")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id, user_id=user.id, enabled=True, status=AutomationStatus.ACTIVE
    )
    db.add(instance)
    await db.flush()
    version = automation.updated_at.isoformat()

    webhook_block = await _make_webhook_trigger_block(db)
    ai_block_a = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="A",
        config={"prompt_template": "A: {webhook_payload}"},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.FREE_PROMPT,
    )
    ai_block_b = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="B",
        config={"prompt_template": "B: {webhook_payload}"},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.FREE_PROMPT,
    )
    delivery_block = (
        (
            await db.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                    AutomationBlock.subtype == "chat",
                    AutomationBlock.enabled == True,  # noqa: E712
                )
            )
        )
        .scalars()
        .first()
    )
    if delivery_block is None:
        delivery_block = AutomationBlock(
            kind=AutomationBlockKind.DELIVERY, subtype="chat", display_name="Chat", enabled=True
        )
        db.add(delivery_block)
    db.add_all([ai_block_a, ai_block_b])
    await db.flush()
    await db.commit()

    trig_a, act_a, del_a = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    trig_b, act_b, del_b = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

    def _chain(trig_id, act_id, del_id, act_block, delivery_position, position):
        return (
            [
                {
                    "id": trig_id,
                    "block_id": str(webhook_block.id),
                    "role": "trigger",
                    "position": position,
                    "params": {},
                },
                {
                    "id": act_id,
                    "block_id": str(act_block.id),
                    "role": "action",
                    "position": position,
                    "params": {},
                },
                {
                    "id": del_id,
                    "block_id": str(delivery_block.id),
                    "role": "delivery",
                    "position": delivery_position,
                    "params": {},
                },
            ],
            [
                {"from_step_id": trig_id, "to_step_id": act_id, "outcome_key": None},
                {"from_step_id": act_id, "to_step_id": del_id, "outcome_key": None},
            ],
        )

    steps_a, edges_a = _chain(trig_a, act_a, del_a, ai_block_a, 0, position_a)
    steps_b, edges_b = _chain(trig_b, act_b, del_b, ai_block_b, 1, position_b)
    ordered_steps = (steps_b + steps_a) if submit_b_first else (steps_a + steps_b)
    body = {
        "steps": ordered_steps,
        "edges": edges_a + edges_b,
        "paths": [],
        "version": version,
    }

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        put_resp = await client.put(f"/api/automations/{automation.id}/graph", json=body)
        assert put_resp.status_code == 200, put_resp.text
        get_resp = await client.get(f"/api/automations/{automation.id}")
        assert get_resp.status_code == 200, get_resp.text

    return automation.id, trig_a, trig_b, put_resp.json(), get_resp.json()


@pytest.mark.asyncio
async def test_save_response_webhooks_order_matches_get_when_positions_differ(db):
    """With
    trigger B submitted FIRST in the request body but at a LATER position
    than trigger A, the pre-fix code ordered the save response's
    ``webhooks`` list by PAYLOAD order (B, A) — a subsequent GET (which
    has always used the position-ordered query) then showed A first,
    disagreeing with the save response for the exact same two rows."""
    user = await _make_user(db)
    automation_id, trig_a, trig_b, put_body, get_body = await _save_two_webhook_trigger_automation(
        db, user, position_a=0, position_b=1, submit_b_first=True
    )

    put_order = [w["step_id"] for w in put_body["webhooks"]]
    get_order = [w["step_id"] for w in get_body["webhooks"]]
    assert put_order == [trig_a, trig_b], f"expected position order [A, B], got {put_order}"
    assert put_order == get_order, (
        f"save response order {put_order} must match GET's order {get_order} for the "
        "identical two rows"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("low_on_first_step", [True, False])
async def test_position_tie_falls_back_to_row_id(db, low_on_first_step):
    """``test_position_tie_order_
    is_deterministic`` (below) only proves save-vs-GET SELF-consistency —
    which a tiebreak-free query trivially satisfies on a small, freshly-
    written table (Postgres happens to return a stable scan order there
    regardless of ``ORDER BY``). It can never distinguish "ordered by id"
    from "ordered by whatever the join emitted", so dropping
    ``AutomationTriggerWebhook.id`` from ``_webhook_credential_select``'s
    ``ORDER BY`` left it green.

    This test controls the ROW IDS directly (``LOW``/``HIGH`` — the same
    technique the legacy-row tests already use for a legacy row) and parametrizes
    over WHICH trigger step gets which id, independently of step-creation
    order. With ``id`` in the ``ORDER BY``, the response is id-ascending
    ``[LOW, HIGH]`` regardless of which step got which id. Without it, the
    order instead follows the join's own scan order (step-creation order,
    per ``EXPLAIN`` — trigger_a's row before
    trigger_b's, always) — so exactly ONE of the two parametrizations
    must disagree with id-ascending order the moment that tiebreak is
    missing, which is what makes this reproduce the red
    run (``got ['ffffffff', '00000000']``) rather than merely asserting
    self-consistency.
    """
    low_id = uuid.UUID("00000000-0000-4000-8000-000000000001")
    high_id = uuid.UUID("ffffffff-0000-4000-8000-000000000001")

    user = await _make_user(db)
    automation, trigger_a, trigger_b = await _make_two_chain_webhook_blueprint(
        db, user_id=user.id, published=False
    )
    # A real, reachable tie: both trigger steps saved at the SAME position.
    trigger_a.position = 1
    trigger_b.position = 1
    await db.flush()
    instance = await _seed_instance_for_private_automation(db, automation, user.id)

    from backend.automations.webhooks import hash_secret

    # trigger_a is always created BEFORE trigger_b (step-creation order,
    # what a tiebreak-free scan would follow) — assigning the LOW id to
    # whichever step `low_on_first_step` names decouples "gets the low
    # id" from "was created first", so one parametrization always
    # disagrees with step-creation order.
    id_by_step = (
        {trigger_a.id: low_id, trigger_b.id: high_id}
        if low_on_first_step
        else {trigger_a.id: high_id, trigger_b.id: low_id}
    )
    # Both rows inserted in the SAME transaction (a genuine `created_at`
    # tie too — server_default=NOW() is the transaction timestamp under
    # Postgres) — position AND
    # created_at both tie, leaving `id` as the only remaining
    # discriminator.
    for step in (trigger_a, trigger_b):
        db.add(
            AutomationTriggerWebhook(
                id=id_by_step[step.id],
                webhook_id=f"tie-{uuid.uuid4()}",
                automation_id=automation.id,
                step_id=step.id,
                instance_id=instance.id,
                secret_hash=hash_secret(f"secret-{id_by_step[step.id]}"),
                auth_type="token",
            )
        )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        get_resp = await client.get(f"/api/automations/{automation.id}")
    assert get_resp.status_code == 200, get_resp.text

    order_ids = [id_by_step[uuid.UUID(w["step_id"])] for w in get_resp.json()["webhooks"]]
    assert order_ids == sorted(order_ids), (
        f"position+created_at tie must fall back to row id ascending; "
        f"got {[str(i) for i in order_ids]}"
    )


@pytest.mark.asyncio
async def test_position_tie_order_is_deterministic(db):
    """The tiebreak matters: two
    trigger steps saved at the SAME position (nothing requires distinct
    positions) must still resolve to a STABLE order — identical between
    the save response, a GET immediately after, and a SECOND GET — never
    flip-flopping between calls."""
    user = await _make_user(db)
    automation_id, trig_a, trig_b, put_body, get_body = await _save_two_webhook_trigger_automation(
        db, user, position_a=1, position_b=1, submit_b_first=True
    )

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        get_resp_2 = await client.get(f"/api/automations/{automation_id}")
    assert get_resp_2.status_code == 200, get_resp_2.text

    put_order = [w["step_id"] for w in put_body["webhooks"]]
    get_order = [w["step_id"] for w in get_body["webhooks"]]
    get_order_2 = [w["step_id"] for w in get_resp_2.json()["webhooks"]]
    assert set(put_order) == {trig_a, trig_b}
    assert put_order == get_order == get_order_2, (
        f"a position TIE must still be deterministic: save={put_order}, "
        f"get_1={get_order}, get_2={get_order_2}"
    )


# ===========================================================================
# 3. Private automation: a graph save can now mint MORE THAN ONE new
#    webhook-trigger credential in a single save (the old
#    ``too_many_new_webhook_triggers`` cap is retired).
# ===========================================================================


@pytest.mark.asyncio
async def test_private_automation_graph_save_adds_two_webhook_triggers_one_save(db):
    """A brand-new private automation (no steps yet, built directly since
    ``create_automation``'s fixed 3-step shape only ever has one trigger)
    saves a graph with TWO NEW ``trigger/webhook`` steps in ONE
    ``PUT /{id}/graph`` call. Before per-trigger credentials this 422'd
    (``too_many_new_webhook_triggers``); now both mint, both appear in the
    response's ``webhooks`` list with secrets, and rotating one leaves the
    other's secret untouched — same guarantees as the shared-blueprint path,
    proven here for the PRIVATE one."""
    user = await _make_user(db)
    automation = Automation(user_id=user.id, display_name="Empty private automation")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id, user_id=user.id, enabled=True, status=AutomationStatus.ACTIVE
    )
    db.add(instance)
    await db.flush()
    version = automation.updated_at.isoformat()

    webhook_block = await _make_webhook_trigger_block(db)
    ai_block_a = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="A",
        config={"prompt_template": "A: {webhook_payload}"},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.FREE_PROMPT,
    )
    ai_block_b = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="B",
        config={"prompt_template": "B: {webhook_payload}"},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.FREE_PROMPT,
    )
    delivery_block = (
        (
            await db.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                    AutomationBlock.subtype == "chat",
                    AutomationBlock.enabled == True,  # noqa: E712
                )
            )
        )
        .scalars()
        .first()
    )
    if delivery_block is None:
        delivery_block = AutomationBlock(
            kind=AutomationBlockKind.DELIVERY, subtype="chat", display_name="Chat", enabled=True
        )
        db.add(delivery_block)
    db.add_all([ai_block_a, ai_block_b])
    await db.flush()
    await db.commit()

    trig_a, act_a, del_a = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    trig_b, act_b, del_b = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    body = {
        "steps": [
            {
                "id": trig_a,
                "block_id": str(webhook_block.id),
                "role": "trigger",
                "position": 0,
                "params": {},
            },
            {
                "id": act_a,
                "block_id": str(ai_block_a.id),
                "role": "action",
                "position": 0,
                "params": {},
            },
            {
                "id": del_a,
                "block_id": str(delivery_block.id),
                "role": "delivery",
                "position": 0,
                "params": {},
            },
            {
                "id": trig_b,
                "block_id": str(webhook_block.id),
                "role": "trigger",
                "position": 1,
                "params": {},
            },
            {
                "id": act_b,
                "block_id": str(ai_block_b.id),
                "role": "action",
                "position": 1,
                "params": {},
            },
            {
                "id": del_b,
                "block_id": str(delivery_block.id),
                "role": "delivery",
                "position": 1,
                "params": {},
            },
        ],
        "edges": [
            {"from_step_id": trig_a, "to_step_id": act_a, "outcome_key": None},
            {"from_step_id": act_a, "to_step_id": del_a, "outcome_key": None},
            {"from_step_id": trig_b, "to_step_id": act_b, "outcome_key": None},
            {"from_step_id": act_b, "to_step_id": del_b, "outcome_key": None},
        ],
        "paths": [],
        "version": version,
    }

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(f"/api/automations/{automation.id}/graph", json=body)
    assert resp.status_code == 200, resp.text
    webhooks = resp.json()["webhooks"]
    assert len(webhooks) == 2, f"both new webhook-trigger steps must mint, got {webhooks}"
    assert {w["step_id"] for w in webhooks} == {trig_a, trig_b}
    assert all(w["secret"] for w in webhooks)
    assert len({w["secret"] for w in webhooks}) == 2

    rows = (
        (
            await db.execute(
                select(AutomationTriggerWebhook).where(
                    AutomationTriggerWebhook.automation_id == automation.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_private_rotate_ambiguous_without_step_id_then_each_independently(session_factory):
    """The PRIVATE rotate route (``POST /{id}/webhook/rotate``) gets the
    SAME per-step disambiguation as the instance-scoped one."""
    user = await _make_committed_user(session_factory)
    async with session_factory() as s:
        automation, trigger_a, trigger_b = await _make_two_chain_webhook_blueprint(
            s, user_id=user.id, published=False
        )
        instance = await _seed_instance_for_private_automation(s, automation, user.id)
        await s.commit()
        automation_id, trigger_a_id, trigger_b_id = automation.id, trigger_a.id, trigger_b.id

    from backend.services._automations_shared import mint_trigger_webhook

    async with session_factory() as s:
        block_a = await s.get(AutomationBlock, trigger_a.block_id)
        block_b = await s.get(AutomationBlock, trigger_b.block_id)
        url_a, secret_a, *_ = await mint_trigger_webhook(
            s, automation_id, trigger_a_id, block_a, instance_id=instance.id
        )
        url_b, secret_b, *_ = await mint_trigger_webhook(
            s, automation_id, trigger_b_id, block_b, instance_id=instance.id
        )
        await s.commit()

    rotate_app = _rotate_app(user)
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        ambiguous = await client.post(f"/api/automations/{automation_id}/webhook/rotate")
        assert ambiguous.status_code == 409, ambiguous.text
        detail = ambiguous.json()["detail"]
        assert detail["code"] == "webhook_step_id_required"
        assert set(detail["step_ids"]) == {str(trigger_a_id), str(trigger_b_id)}

        rotate_a = await client.post(
            f"/api/automations/{automation_id}/webhook/rotate",
            params={"step_id": str(trigger_a_id)},
        )
    assert rotate_a.status_code == 200, rotate_a.text
    rotated = {w["step_id"]: w for w in rotate_a.json()["webhooks"]}
    assert rotated[str(trigger_a_id)]["secret"] not in (None, secret_a)
    assert rotated[str(trigger_b_id)]["secret"] is None

    # An unknown step_id is a clean 400, not a 404/500.
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        bad = await client.post(
            f"/api/automations/{automation_id}/webhook/rotate",
            params={"step_id": str(uuid.uuid4())},
        )
    assert bad.status_code == 400, bad.text


@pytest.mark.asyncio
async def test_rotate_legacy_null_step_id_row_ambiguous_409_includes_row_id(session_factory):
    """A 409 for an ambiguous rotate must
    NOT silently drop a legacy ``step_id IS NULL`` row (predates
    per-step credentials) from ``.detail["step_ids"]`` — that list must
    always have exactly ``len(rows)`` entries. Before the fix, this candidate
    list was filtered to non-NULL step ids only, so "2 webhook
    credentials" would 409 naming only 1 candidate, and the legacy row
    could never be targeted via ``step_id`` at all. The fix: a legacy
    row's OWN internal id stands in for its (nonexistent) step id, both in
    the 409's candidate list AND as an accepted value for the ``step_id``
    query param."""
    user = await _make_committed_user(session_factory)
    async with session_factory() as s:
        automation, trigger_a, _trigger_b = await _make_two_chain_webhook_blueprint(
            s, user_id=user.id, published=False
        )
        instance = await _seed_instance_for_private_automation(s, automation, user.id)
        await s.commit()
        automation_id, trigger_a_id, instance_id = automation.id, trigger_a.id, instance.id

    from backend.automations.webhooks import hash_secret

    legacy_row_id = uuid.uuid4()
    async with session_factory() as s:
        from backend.services._automations_shared import mint_trigger_webhook

        block_a = await s.get(AutomationBlock, trigger_a.block_id)
        await mint_trigger_webhook(s, automation_id, trigger_a_id, block_a, instance_id=instance_id)
        # A legacy row: step_id IS NULL (migration 0076's one-time
        # backfill couldn't always resolve one) — built directly, since
        # nothing in the current codebase ever mints one this way anymore.
        s.add(
            AutomationTriggerWebhook(
                id=legacy_row_id,
                webhook_id=f"legacy-{uuid.uuid4()}",
                automation_id=automation_id,
                step_id=None,
                instance_id=instance_id,
                secret_hash=hash_secret("legacy-secret"),
                auth_type="token",
            )
        )
        await s.commit()

    rotate_app = _rotate_app(user)
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        ambiguous = await client.post(f"/api/automations/{automation_id}/webhook/rotate")
        assert ambiguous.status_code == 409, ambiguous.text
        detail = ambiguous.json()["detail"]
        assert detail["code"] == "webhook_step_id_required"
        assert len(detail["step_ids"]) == 2, (
            f"the candidate list must name BOTH rows (1 normal + 1 legacy), "
            f"got {detail['step_ids']}"
        )
        assert str(trigger_a_id) in detail["step_ids"]
        assert str(legacy_row_id) in detail["step_ids"], (
            "the legacy row's OWN id must stand in for its missing step_id, "
            "not be silently dropped from the candidate list"
        )

        # Rotating BY the legacy row's own id (not a step id) must work.
        rotate_legacy = await client.post(
            f"/api/automations/{automation_id}/webhook/rotate",
            params={"step_id": str(legacy_row_id)},
        )
    assert rotate_legacy.status_code == 200, rotate_legacy.text
    webhooks = rotate_legacy.json()["webhooks"]
    legacy_entries = [w for w in webhooks if w["step_id"] is None]
    assert len(legacy_entries) == 1
    assert legacy_entries[0]["secret"] is not None, "the legacy row must be the one rotated"
    normal_entries = [w for w in webhooks if w["step_id"] == str(trigger_a_id)]
    assert len(normal_entries) == 1
    assert normal_entries[0]["secret"] is None, "rotating the legacy row must not touch trigger_a"


@pytest.mark.asyncio
async def test_webhook_credential_out_rotate_token_makes_legacy_row_rotatable_without_409(
    session_factory,
):
    """``WebhookCredentialOut.rotate_token`` — always
    non-null (``step_id`` when set, else the row's own internal id, the
    SAME value the ambiguous-409's ``step_ids`` would otherwise force the
    caller to guess at) — makes the 409 tested above unreachable from a
    caller that always sends this value: read it straight off a GET, no
    need to hit the 409 first to learn the legacy row's own id."""
    user = await _make_committed_user(session_factory)
    async with session_factory() as s:
        automation, trigger_a, _trigger_b = await _make_two_chain_webhook_blueprint(
            s, user_id=user.id, published=False
        )
        instance = await _seed_instance_for_private_automation(s, automation, user.id)
        await s.commit()
        automation_id, trigger_a_id, instance_id = automation.id, trigger_a.id, instance.id

    from backend.automations.webhooks import hash_secret

    legacy_row_id = uuid.uuid4()
    async with session_factory() as s:
        from backend.services._automations_shared import mint_trigger_webhook

        block_a = await s.get(AutomationBlock, trigger_a.block_id)
        await mint_trigger_webhook(s, automation_id, trigger_a_id, block_a, instance_id=instance_id)
        s.add(
            AutomationTriggerWebhook(
                id=legacy_row_id,
                webhook_id=f"legacy-{uuid.uuid4()}",
                automation_id=automation_id,
                step_id=None,
                instance_id=instance_id,
                secret_hash=hash_secret("legacy-secret"),
                auth_type="token",
            )
        )
        await s.commit()

    rotate_app = _rotate_app(user)
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        get_resp = await client.get(f"/api/automations/{automation_id}")
        assert get_resp.status_code == 200, get_resp.text
        webhooks = get_resp.json()["webhooks"]
        assert len(webhooks) == 2
        normal_entry = next(w for w in webhooks if w["step_id"] == str(trigger_a_id))
        legacy_entry = next(w for w in webhooks if w["step_id"] is None)
        assert normal_entry["rotate_token"] == str(trigger_a_id), (
            "a normal row's rotate_token must equal its own step_id"
        )
        assert legacy_entry["rotate_token"] == str(legacy_row_id), (
            "a legacy row's rotate_token must equal ITS OWN internal id, since it has no step_id"
        )

        # Rotating by rotate_token, straight from the GET response, works
        # on the FIRST try — no 409 round trip needed to learn the id.
        rotate_resp = await client.post(
            f"/api/automations/{automation_id}/webhook/rotate",
            params={"step_id": legacy_entry["rotate_token"]},
        )
    assert rotate_resp.status_code == 200, rotate_resp.text
    rotated = rotate_resp.json()["webhooks"]
    rotated_legacy = next(w for w in rotated if w["step_id"] is None)
    assert rotated_legacy["secret"] is not None
    rotated_normal = next(w for w in rotated if w["step_id"] == str(trigger_a_id))
    assert rotated_normal["secret"] is None, "rotating the legacy row must not touch trigger_a"


@pytest.mark.asyncio
async def test_rotate_instance_legacy_null_step_id_row_ambiguous_409_includes_row_id(
    session_factory,
):
    """The same fix, for the instance-scoped rotate
    (``POST .../instance/webhook/rotate``) — a SEPARATE implementation
    from the private rotate's, so it needs its own proof."""
    user = await _make_committed_user(session_factory)
    async with session_factory() as s:
        automation, trigger_a, trigger_b = await _make_two_chain_webhook_blueprint(s, user_id=None)
        await offer_blueprint(s, automation.id, user.id)
        await s.commit()
        automation_id, trigger_a_id, trigger_b_id = automation.id, trigger_a.id, trigger_b.id

    app = _webhook_app_for_user(session_factory, user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        enable_resp = await client.post(
            f"/api/automations/blueprints/{automation_id}/enable", json={}
        )
    assert enable_resp.status_code == 200, enable_resp.text
    instance_id = uuid.UUID(enable_resp.json()["instance_id"])
    # enable_blueprint already mints one row EACH for trigger_a/trigger_b
    # (the per-step minting) — the legacy row added below is
    # a THIRD row for this instance.

    from backend.automations.webhooks import hash_secret

    legacy_row_id = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            AutomationTriggerWebhook(
                id=legacy_row_id,
                webhook_id=f"legacy-{uuid.uuid4()}",
                automation_id=automation_id,
                step_id=None,
                instance_id=instance_id,
                secret_hash=hash_secret("legacy-secret"),
                auth_type="token",
            )
        )
        await s.commit()

    rotate_app = _rotate_app(user)
    async with AsyncClient(
        transport=ASGITransport(app=rotate_app), base_url="http://test"
    ) as client:
        ambiguous = await client.post(
            f"/api/automations/blueprints/{automation_id}/instance/webhook/rotate"
        )
        assert ambiguous.status_code == 409, ambiguous.text
        detail = ambiguous.json()["detail"]
        assert len(detail["step_ids"]) == 3, (
            f"the candidate list must name ALL THREE rows (2 normal + 1 legacy), "
            f"got {detail['step_ids']}"
        )
        assert str(trigger_a_id) in detail["step_ids"]
        assert str(trigger_b_id) in detail["step_ids"]
        assert str(legacy_row_id) in detail["step_ids"]

        rotate_legacy = await client.post(
            f"/api/automations/blueprints/{automation_id}/instance/webhook/rotate",
            params={"step_id": str(legacy_row_id)},
        )
    assert rotate_legacy.status_code == 200, rotate_legacy.text
    webhooks = rotate_legacy.json()["webhooks"]
    legacy_entries = [w for w in webhooks if w["step_id"] is None]
    assert len(legacy_entries) == 1
    assert legacy_entries[0]["secret"] is not None


# ===========================================================================
# 4. Admin add-trigger: ONE save adding TWO new webhook-trigger steps mints
#    a credential for EVERY existing instance x EVERY new step. Removal
#    still cascades PER STEP (the other trigger's rows survive).
# ===========================================================================


async def _add_second_enabler(
    session_factory: async_sessionmaker, blueprint_id: uuid.UUID, saved_steps: list[dict]
) -> uuid.UUID:
    """Commit a SECOND real ``AutomationInstance`` (+ matching
    instance-steps) of an ALREADY-saved-and-published blueprint, without
    re-saving its graph — mirrors ``_publish_and_enable``'s own tail half
    (the direct-ORM 'simulate a real enabler' commit), reused here to add a
    second, independent enabler of the SAME steps."""
    async with session_factory() as s:
        await s.flush()
        owner = User(
            email=f"owner2-{uuid.uuid4()}@test.local",
            display_name="Second Owner",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(owner)
        await s.flush()
        instance = AutomationInstance(blueprint_id=blueprint_id, user_id=owner.id, enabled=True)
        s.add(instance)
        await s.flush()
        for step in saved_steps:
            s.add(
                AutomationInstanceStep(
                    instance_id=instance.id,
                    step_id=uuid.UUID(step["id"]),
                    params=step["params"],
                    next_run_at=(datetime.now(UTC) if step["role"] == "trigger" else None),
                )
            )
        await s.commit()
        return instance.id


@pytest.mark.asyncio
async def test_admin_save_adds_two_webhook_triggers_mints_for_every_live_enabler(
    session_factory,
):
    """Two PRE-EXISTING enablers of a scheduled blueprint; ONE confirmed
    admin save swaps the scheduled trigger for TWO new webhook triggers.
    Before per-trigger credentials this 422'd outright (at most one new webhook-trigger step
    per save); now both mint, one credential row EACH per existing
    instance (2 enablers x 2 new steps = 4 rows)."""
    async with session_factory() as s:
        admin = await _make_admin_user(s)
        blueprint = await _make_blueprint(s)
        blueprint.published = True
        scheduled_trigger_block, action_block, delivery_block = await _make_full_block_set(s)
        webhook_trigger_block = await _make_trigger_webhook_block(s)
        await s.commit()
        await s.refresh(admin)
        await s.refresh(blueprint)
        blueprint_updated_at = blueprint.updated_at.isoformat()
        blueprint_id = blueprint.id
        scheduled_trigger_block_id = scheduled_trigger_block.id
        webhook_trigger_block_id = webhook_trigger_block.id
        action_block_id, delivery_block_id = action_block.id, delivery_block.id

    app = _make_admin_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        step_ids, instance1_id = await _publish_and_enable(
            session_factory,
            client,
            blueprint_id,
            scheduled_trigger_block_id,
            action_block_id,
            delivery_block_id,
            version=blueprint_updated_at,
        )

        current = (await client.get(f"/api/admin/automation-blueprints/{blueprint_id}")).json()
        instance2_id = await _add_second_enabler(session_factory, blueprint_id, current["steps"])

        # Swap the scheduled trigger for TWO new webhook triggers, both
        # feeding the SAME (surviving) action step — a 2-source fan-in, so
        # each new trigger must set its own output_key.
        new_trigger_1 = str(uuid.uuid4())
        new_trigger_2 = str(uuid.uuid4())
        body = _graph_save_body(
            current["updated_at"],
            steps=[
                {
                    "id": new_trigger_1,
                    "block_id": str(webhook_trigger_block_id),
                    "role": "trigger",
                    "position": 0,
                    "params": {},
                    "output_key": "trigger_one",
                },
                {
                    "id": new_trigger_2,
                    "block_id": str(webhook_trigger_block_id),
                    "role": "trigger",
                    "position": 1,
                    "params": {},
                    "output_key": "trigger_two",
                },
                {
                    "id": step_ids["action_id"],
                    "block_id": str(action_block_id),
                    "role": "action",
                    "position": 0,
                    "params": {},
                },
                {
                    "id": step_ids["delivery_id"],
                    "block_id": str(delivery_block_id),
                    "role": "delivery",
                    "position": 1,
                    "params": {},
                },
            ],
        )
        body["edges"] = [
            {
                "from_step_id": new_trigger_1,
                "to_step_id": step_ids["action_id"],
                "outcome_key": None,
            },
            {
                "from_step_id": new_trigger_2,
                "to_step_id": step_ids["action_id"],
                "outcome_key": None,
            },
            {
                "from_step_id": step_ids["action_id"],
                "to_step_id": step_ids["delivery_id"],
                "outcome_key": None,
            },
        ]

        refused = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=body
        )
        assert refused.status_code == 409, refused.text
        refused_detail = refused.json()["detail"]
        assert refused_detail["code"] == CONFIRM_REQUIRED_CODE
        assert refused_detail["flag"] == CONFIRM_FLAG_TRIGGER_WEBHOOK_ADDITION
        assert refused_detail["affected_instances"] == 2, (
            "both pre-existing enablers must be counted, not just one"
        )

        body["confirm_trigger_webhook_addition"] = True
        confirmed = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=body
        )
        await _drain_admin_tasks()
    assert confirmed.status_code == 200, confirmed.text

    async with session_factory() as s:
        rows = (
            (
                await s.execute(
                    select(AutomationTriggerWebhook).where(
                        AutomationTriggerWebhook.step_id.in_(
                            [uuid.UUID(new_trigger_1), uuid.UUID(new_trigger_2)]
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 4, (
        f"2 new webhook-trigger steps x 2 pre-existing instances = 4 rows, got {len(rows)}"
    )
    by_step_and_instance = {(r.step_id, r.instance_id) for r in rows}
    assert by_step_and_instance == {
        (uuid.UUID(new_trigger_1), instance1_id),
        (uuid.UUID(new_trigger_1), instance2_id),
        (uuid.UUID(new_trigger_2), instance1_id),
        (uuid.UUID(new_trigger_2), instance2_id),
    }

    # --- removal cascades PER STEP: removing trigger_one must not touch
    # trigger_two's rows for either instance. ------------------------------
    async with session_factory() as s:
        blueprint_row = await s.get(Automation, blueprint_id)
        version2 = blueprint_row.updated_at.isoformat()

    app2 = _make_admin_app(admin)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
        removal_body = _graph_save_body(
            version2,
            steps=[
                {
                    "id": new_trigger_2,
                    "block_id": str(webhook_trigger_block_id),
                    "role": "trigger",
                    "position": 1,
                    "params": {},
                },
                {
                    "id": step_ids["action_id"],
                    "block_id": str(action_block_id),
                    "role": "action",
                    "position": 0,
                    "params": {},
                },
                {
                    "id": step_ids["delivery_id"],
                    "block_id": str(delivery_block_id),
                    "role": "delivery",
                    "position": 1,
                    "params": {},
                },
            ],
        )
        removal_body["edges"] = [
            {
                "from_step_id": new_trigger_2,
                "to_step_id": step_ids["action_id"],
                "outcome_key": None,
            },
            {
                "from_step_id": step_ids["action_id"],
                "to_step_id": step_ids["delivery_id"],
                "outcome_key": None,
            },
        ]
        refused_removal = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=removal_body
        )
        assert refused_removal.status_code == 409, refused_removal.text

        removal_body["confirm_trigger_webhook_removal"] = True
        confirmed_removal = await client.put(
            f"/api/admin/automation-blueprints/{blueprint_id}/graph", json=removal_body
        )
        await _drain_admin_tasks()
    assert confirmed_removal.status_code == 200, confirmed_removal.text

    async with session_factory() as s:
        remaining = (
            (
                await s.execute(
                    select(AutomationTriggerWebhook).where(
                        AutomationTriggerWebhook.step_id.in_(
                            [uuid.UUID(new_trigger_1), uuid.UUID(new_trigger_2)]
                        )
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(remaining) == 2, "removing trigger_one must delete ONLY its own 2 rows"
    assert {r.step_id for r in remaining} == {uuid.UUID(new_trigger_2)}
    assert {r.instance_id for r in remaining} == {instance1_id, instance2_id}, (
        "trigger_two's rows for BOTH instances must survive trigger_one's removal untouched"
    )


# ===========================================================================
# 5. Multiple trigger/scheduled steps: each keeps its own next_run_at
#    cursor, and the scheduler claims each independently — the two-key
#    schedule overlay rule applies PER STEP, not automation-wide.
# ===========================================================================


@pytest.mark.asyncio
async def test_two_scheduled_triggers_each_own_cursor_both_claimed(session_factory):
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.local",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(user)
        await s.flush()

        scheduled_block = AutomationBlock(
            kind=AutomationBlockKind.TRIGGER,
            subtype="scheduled",
            display_name="Scheduled",
            enabled=True,
        )
        s.add(scheduled_block)
        ai_block = AutomationBlock(
            kind=AutomationBlockKind.ACTION,
            subtype="ai_step",
            display_name="AI",
            config={"prompt_template": "hi"},
            parameter_schema={},
            max_autonomy="read_only",
            enabled=True,
            source=AiStepSource.FREE_PROMPT,
        )
        s.add(ai_block)
        delivery_block = AutomationBlock(
            kind=AutomationBlockKind.DELIVERY, subtype="chat", display_name="Chat", enabled=True
        )
        s.add(delivery_block)
        await s.flush()

        automation = Automation(user_id=user.id, display_name="Two scheduled triggers")
        s.add(automation)
        await s.flush()

        # Trigger A: interval_seconds only. Trigger B: cron only — each
        # feeds its OWN action/delivery chain (no fan-in).
        trigger_a = AutomationStep(
            automation_id=automation.id,
            block_id=scheduled_block.id,
            role=StepRole.TRIGGER,
            position=0,
            params={"interval_seconds": 111},
        )
        trigger_b = AutomationStep(
            automation_id=automation.id,
            block_id=scheduled_block.id,
            role=StepRole.TRIGGER,
            position=1,
            params={"cron": "15 9 * * *"},
        )
        s.add_all([trigger_a, trigger_b])
        action_a = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=0,
            params={},
        )
        action_b = AutomationStep(
            automation_id=automation.id,
            block_id=ai_block.id,
            role=StepRole.ACTION,
            position=1,
            params={},
        )
        s.add_all([action_a, action_b])
        delivery_a = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=0,
            params={},
        )
        delivery_b = AutomationStep(
            automation_id=automation.id,
            block_id=delivery_block.id,
            role=StepRole.DELIVERY,
            position=1,
            params={},
        )
        s.add_all([delivery_a, delivery_b])
        await s.flush()

        s.add_all(
            [
                AutomationEdge(
                    automation_id=automation.id, from_step_id=trigger_a.id, to_step_id=action_a.id
                ),
                AutomationEdge(
                    automation_id=automation.id, from_step_id=action_a.id, to_step_id=delivery_a.id
                ),
                AutomationEdge(
                    automation_id=automation.id, from_step_id=trigger_b.id, to_step_id=action_b.id
                ),
                AutomationEdge(
                    automation_id=automation.id, from_step_id=action_b.id, to_step_id=delivery_b.id
                ),
            ]
        )

        instance = AutomationInstance(
            blueprint_id=automation.id,
            user_id=user.id,
            enabled=True,
            status=AutomationStatus.ACTIVE,
        )
        s.add(instance)
        await s.flush()

        due_at = datetime.now(UTC) - timedelta(minutes=1)
        inst_step_a = AutomationInstanceStep(
            instance_id=instance.id,
            step_id=trigger_a.id,
            params=trigger_a.params,
            next_run_at=due_at,
        )
        inst_step_b = AutomationInstanceStep(
            instance_id=instance.id,
            step_id=trigger_b.id,
            params=trigger_b.params,
            next_run_at=due_at,
        )
        s.add_all([inst_step_a, inst_step_b])
        await s.commit()

        instance_id = instance.id
        trigger_a_id, trigger_b_id = trigger_a.id, trigger_b.id

    async with session_factory() as s:
        claimed = await claim_due_instance_trigger_steps(s, datetime.now(UTC), limit=10)
        await s.commit()  # release the FOR UPDATE SKIP LOCKED row locks

    claimed_by_step = {c.step_id: c for c in claimed if c.instance_id == instance_id}
    assert {trigger_a_id, trigger_b_id} <= set(claimed_by_step), (
        "both due trigger steps of the SAME instance must be claimed in one batch — "
        f"claimed step ids: {set(claimed_by_step)}"
    )
    # Each claimed row keeps its OWN params — no cross-step leakage.
    assert claimed_by_step[trigger_a_id].params == {"interval_seconds": 111}
    assert claimed_by_step[trigger_b_id].params == {"cron": "15 9 * * *"}


@pytest.mark.asyncio
async def test_two_scheduled_triggers_recompute_cursor_per_step_via_enable(db):
    """The two-key schedule overlay rule (``normalize_trigger_schedule_
    override``/``effective_trigger_params``) is applied PER STEP when
    ``enable_blueprint`` computes each trigger's initial cursor — an
    ``interval_seconds`` override on one step must never leak an
    ``interval_seconds`` key onto a SIBLING step whose own default is
    ``cron``-only, and vice versa."""
    user = await _make_user(db)

    scheduled_block = AutomationBlock(
        kind=AutomationBlockKind.TRIGGER,
        subtype="scheduled",
        display_name="Scheduled",
        enabled=True,
    )
    ai_block_a = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="A",
        config={"prompt_template": "a"},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.FREE_PROMPT,
    )
    ai_block_b = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="B",
        config={"prompt_template": "b"},
        parameter_schema={},
        max_autonomy="read_only",
        enabled=True,
        source=AiStepSource.FREE_PROMPT,
    )
    delivery_block = AutomationBlock(
        kind=AutomationBlockKind.DELIVERY, subtype="chat", display_name="Chat", enabled=True
    )
    db.add_all([scheduled_block, ai_block_a, ai_block_b, delivery_block])
    await db.flush()

    automation = Automation(
        user_id=None, display_name="Two scheduled, both defaults", published=True
    )
    db.add(automation)
    await db.flush()
    await offer_blueprint(db, automation.id, user.id)

    trigger_a = AutomationStep(
        automation_id=automation.id,
        block_id=scheduled_block.id,
        role=StepRole.TRIGGER,
        position=0,
        params={"interval_seconds": 222},
    )
    trigger_b = AutomationStep(
        automation_id=automation.id,
        block_id=scheduled_block.id,
        role=StepRole.TRIGGER,
        position=1,
        params={"cron": "30 10 * * *"},
    )
    db.add_all([trigger_a, trigger_b])
    action_a = AutomationStep(
        automation_id=automation.id,
        block_id=ai_block_a.id,
        role=StepRole.ACTION,
        position=0,
        params={},
    )
    action_b = AutomationStep(
        automation_id=automation.id,
        block_id=ai_block_b.id,
        role=StepRole.ACTION,
        position=1,
        params={},
    )
    db.add_all([action_a, action_b])
    delivery_a = AutomationStep(
        automation_id=automation.id,
        block_id=delivery_block.id,
        role=StepRole.DELIVERY,
        position=0,
        params={},
    )
    delivery_b = AutomationStep(
        automation_id=automation.id,
        block_id=delivery_block.id,
        role=StepRole.DELIVERY,
        position=1,
        params={},
    )
    db.add_all([delivery_a, delivery_b])
    await db.flush()

    db.add_all(
        [
            AutomationEdge(
                automation_id=automation.id, from_step_id=trigger_a.id, to_step_id=action_a.id
            ),
            AutomationEdge(
                automation_id=automation.id, from_step_id=action_a.id, to_step_id=delivery_a.id
            ),
            AutomationEdge(
                automation_id=automation.id, from_step_id=trigger_b.id, to_step_id=action_b.id
            ),
            AutomationEdge(
                automation_id=automation.id, from_step_id=action_b.id, to_step_id=delivery_b.id
            ),
        ]
    )
    await db.commit()

    app = _make_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/automations/blueprints/{automation.id}/enable", json={})
    assert resp.status_code == 200, resp.text
    steps_by_id = {s["id"]: s for s in resp.json()["steps"]}
    params_a = steps_by_id[str(trigger_a.id)]["params"]
    params_b = steps_by_id[str(trigger_b.id)]["params"]
    assert params_a.get("interval_seconds") == 222
    assert params_a.get("cron") is None, "trigger_b's cron must never leak onto trigger_a"
    assert params_b.get("cron") == "30 10 * * *"
    assert params_b.get("interval_seconds") is None, (
        "trigger_a's interval_seconds must never leak onto trigger_b"
    )
    assert steps_by_id[str(trigger_a.id)]["next_run_at"] is not None
    assert steps_by_id[str(trigger_b.id)]["next_run_at"] is not None
