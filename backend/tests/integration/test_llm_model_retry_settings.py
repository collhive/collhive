"""Per-model retry settings — the five ``llm_models``
columns through the REST routes, the shared service validation, and the
Admin Assistant's model tools (confirm gate + ``audit_admin_actions``).

No runtime behaviour is tested here: this only stores the settings; the engine
reads them. The migration's defaults and CHECKs are covered
by ``backend/tests/contracts/test_migrations_part*.py``.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import (
    DEFAULT_HONOR_RETRY_AFTER,
    DEFAULT_LLM_MAX_RETRIES,
    DEFAULT_LLM_OUTPUT_RETRIES,
    DEFAULT_RETRY_AFTER_MAX_SECONDS,
    DEFAULT_RETRY_FIXED_WAIT_SECONDS,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    RetryWaitStrategy,
)
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.providers.registry import clear_model_cache
from backend.services.llm_models import validate_retry_settings
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

DEFAULTS = {
    "max_retries": DEFAULT_LLM_MAX_RETRIES,
    "honor_retry_after": DEFAULT_HONOR_RETRY_AFTER,
    "retry_after_max_seconds": DEFAULT_RETRY_AFTER_MAX_SECONDS,
    "retry_wait_strategy": RetryWaitStrategy.EXPONENTIAL_JITTER.value,
    "retry_fixed_wait_seconds": DEFAULT_RETRY_FIXED_WAIT_SECONDS,
    "output_retries": DEFAULT_LLM_OUTPUT_RETRIES,
}

# One value just past each bound (backend/constants.py; migration 0131).
OUT_OF_RANGE = [
    ("max_retries", -1),
    ("max_retries", 21),
    ("retry_after_max_seconds", 0),
    ("retry_after_max_seconds", 3601),
    ("retry_fixed_wait_seconds", 0),
    ("retry_fixed_wait_seconds", 301),
    ("output_retries", -1),
    ("output_retries", 6),
]

# Every bound itself.
IN_RANGE = [
    ("max_retries", 0),
    ("max_retries", 20),
    ("retry_after_max_seconds", 1),
    ("retry_after_max_seconds", 3600),
    ("retry_fixed_wait_seconds", 1),
    ("retry_fixed_wait_seconds", 300),
    ("output_retries", 0),
    ("output_retries", 5),
]


@pytest.fixture(autouse=True)
def _clear_model_cache():
    clear_model_cache()
    yield
    clear_model_cache()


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
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _new_admin() -> User:
    uid = uuid.uuid4()
    return User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )


def _new_provider() -> LlmProvider:
    return LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )


async def _seed(db: AsyncSession) -> tuple[User, LlmProvider, LlmModel]:
    admin, provider = _new_admin(), _new_provider()
    db.add_all([admin, provider])
    await db.flush()
    model = LlmModel(
        provider_id=provider.id, model_identifier=f"m-{uuid.uuid4()}", display_name="M"
    )
    db.add(model)
    await db.flush()
    return admin, provider, model


async def _seed_committed(
    session_factory: async_sessionmaker,
) -> tuple[User, LlmProvider, LlmModel]:
    async with session_factory() as s:
        admin, provider = _new_admin(), _new_provider()
        s.add_all([admin, provider])
        await s.flush()
        model = LlmModel(
            provider_id=provider.id, model_identifier=f"m-{uuid.uuid4()}", display_name="M"
        )
        s.add(model)
        await s.commit()
        for row in (admin, provider, model):
            await s.refresh(row)
        return admin, provider, model


def _client(user: User) -> AsyncClient:
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _retry_fields(body: dict) -> dict:
    return {k: body[k] for k in DEFAULTS}


async def _drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_without_retry_fields_takes_the_defaults(db):
    admin, provider, _ = await _seed(db)
    async with _client(admin) as client:
        resp = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={"model_identifier": "gpt-x", "display_name": "GPT X"},
        )
    assert resp.status_code == 201, resp.text
    assert _retry_fields(resp.json()) == DEFAULTS
    row = await db.get(LlmModel, uuid.UUID(resp.json()["id"]))
    await db.refresh(row)
    assert {k: getattr(row, k) for k in DEFAULTS} == DEFAULTS


@pytest.mark.asyncio
async def test_create_and_get_round_trip_every_retry_field(db):
    admin, provider, _ = await _seed(db)
    chosen = {
        "max_retries": 7,
        "honor_retry_after": False,
        "retry_after_max_seconds": 600,
        "retry_wait_strategy": "fixed",
        "retry_fixed_wait_seconds": 30,
        "output_retries": 4,
    }
    async with _client(admin) as client:
        created = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={"model_identifier": "gpt-x", "display_name": "GPT X", **chosen},
        )
        assert created.status_code == 201, created.text
        fetched = await client.get(
            f"/api/admin/providers/{provider.id}/models/{created.json()['id']}"
        )
    assert _retry_fields(created.json()) == chosen
    assert _retry_fields(fetched.json()) == chosen


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value"), IN_RANGE)
async def test_create_accepts_each_bound(db, field, value):
    admin, provider, _ = await _seed(db)
    async with _client(admin) as client:
        resp = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={"model_identifier": "gpt-x", "display_name": "GPT X", field: value},
        )
    assert resp.status_code == 201, resp.text
    assert resp.json()[field] == value


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value"), OUT_OF_RANGE)
async def test_create_refuses_a_value_past_a_bound_with_a_422_naming_the_field(db, field, value):
    admin, provider, _ = await _seed(db)
    async with _client(admin) as client:
        resp = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={"model_identifier": "refused", "display_name": "Refused", field: value},
        )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "out_of_range"
    assert detail["field"] == field
    assert detail["message"]
    rows = (
        (await db.execute(select(LlmModel).where(LlmModel.model_identifier == "refused")))
        .scalars()
        .all()
    )
    assert rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value"), IN_RANGE)
async def test_patch_accepts_each_bound(db, field, value):
    admin, provider, model = await _seed(db)
    async with _client(admin) as client:
        resp = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}", json={field: value}
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()[field] == value


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value"), OUT_OF_RANGE)
async def test_patch_refuses_a_value_past_a_bound_and_leaves_the_row(db, field, value):
    admin, provider, model = await _seed(db)
    async with _client(admin) as client:
        resp = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}", json={field: value}
        )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["field"] == field
    assert resp.json()["detail"]["code"] == "out_of_range"
    await db.refresh(model)
    assert getattr(model, field) == DEFAULTS[field]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", list(DEFAULTS))
async def test_patch_refuses_an_explicit_null(db, field):
    admin, provider, model = await _seed(db)
    async with _client(admin) as client:
        resp = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}", json={field: None}
        )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == {
        "code": "required",
        "field": field,
        "message": f"{field} cannot be empty.",
    }


@pytest.mark.asyncio
async def test_an_unknown_wait_strategy_is_refused(db):
    admin, provider, model = await _seed(db)
    async with _client(admin) as client:
        created = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={"model_identifier": "x", "display_name": "X", "retry_wait_strategy": "linear"},
        )
        patched = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"retry_wait_strategy": "linear"},
        )
    assert created.status_code == 422
    assert patched.status_code == 422
    # FastAPI's own request validation: ``detail`` is a LIST (the second
    # shape the routes' 422 declares), not a RetrySettingError object.
    for resp in (created, patched):
        detail = resp.json()["detail"]
        assert isinstance(detail, list)
        assert detail[0]["loc"][-1] == "retry_wait_strategy"
    await db.refresh(model)
    assert model.retry_wait_strategy == "exponential_jitter"


INT_FIELDS = [
    "max_retries",
    "retry_after_max_seconds",
    "retry_fixed_wait_seconds",
    "output_retries",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", INT_FIELDS)
async def test_a_json_true_for_an_integer_setting_is_refused_and_nothing_is_stored(db, field):
    """StrictInt: lax mode would coerce ``true`` to 1 and store it."""
    admin, provider, model = await _seed(db)
    async with _client(admin) as client:
        created = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={"model_identifier": "bool-made", "display_name": "B", field: True},
        )
        patched = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}", json={field: True}
        )
    for resp in (created, patched):
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert isinstance(detail, list)
        assert detail[0]["loc"][-1] == field
    rows = (
        (await db.execute(select(LlmModel).where(LlmModel.model_identifier == "bool-made")))
        .scalars()
        .all()
    )
    assert rows == []
    await db.refresh(model)
    assert getattr(model, field) == DEFAULTS[field]


@pytest.mark.asyncio
async def test_patching_a_missing_model_is_a_404_before_any_setting_check(db):
    admin, provider, _ = await _seed(db)
    async with _client(admin) as client:
        resp = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{uuid.uuid4()}",
            json={"max_retries": 99},
        )
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_patch_changes_only_the_retry_fields_it_names(db):
    admin, provider, model = await _seed(db)
    async with _client(admin) as client:
        resp = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"retry_wait_strategy": "fixed", "retry_fixed_wait_seconds": 12},
        )
    assert resp.status_code == 200, resp.text
    assert _retry_fields(resp.json()) == {
        **DEFAULTS,
        "retry_wait_strategy": "fixed",
        "retry_fixed_wait_seconds": 12,
    }


# ---------------------------------------------------------------------------
# The shared validation
# ---------------------------------------------------------------------------


def test_validation_ignores_fields_it_is_not_given():
    validate_retry_settings({"display_name": "anything", "context_window": None})


# ---------------------------------------------------------------------------
# Admin Assistant tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_model_tool_returns_the_retry_settings(db):
    admin, provider, model = await _seed(db)
    result = await run_admin_tool(
        get_admin_tool("get_model"),
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    await _drain()
    assert result.status == "success"
    assert _retry_fields(result.payload.model_dump(mode="json")) == DEFAULTS


@pytest.mark.asyncio
async def test_update_model_tool_sets_retry_settings_after_confirm_and_audits(session_factory):
    admin, provider, model = await _seed_committed(session_factory)
    calls: list = []

    async def approve(tool, args):
        calls.append(tool.name)
        return True

    chosen = {
        "max_retries": 5,
        "honor_retry_after": False,
        "retry_after_max_seconds": 900,
        "retry_wait_strategy": "fixed",
        "retry_fixed_wait_seconds": 20,
        "output_retries": 3,
    }
    result = await run_admin_tool(
        get_admin_tool("update_model"),
        {"provider_id": str(provider.id), "model_id": str(model.id), **chosen},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=approve,
    )
    await _drain()

    assert calls == ["update_model"], "the confirm gate must be consulted"
    assert result.status == "success", result
    assert _retry_fields(result.payload.model_dump(mode="json")) == chosen
    async with session_factory() as s:
        row = await s.get(LlmModel, model.id)
        assert {k: getattr(row, k) for k in DEFAULTS} == chosen
        actions = (
            (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == admin.id,
                        AdminAction.action_type == AdminActionType.MODEL_UPDATED.value,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(actions) == 1
    assert actions[0].status == "confirmed"
    assert actions[0].confirmed_payload == {"model_id": str(model.id), **chosen}


@pytest.mark.asyncio
async def test_update_model_tool_declined_changes_nothing(session_factory):
    admin, provider, model = await _seed_committed(session_factory)

    async def decline(tool, args):
        return False

    result = await run_admin_tool(
        get_admin_tool("update_model"),
        {"provider_id": str(provider.id), "model_id": str(model.id), "max_retries": 9},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=decline,
    )
    await _drain()

    assert result.status == "declined"
    async with session_factory() as s:
        row = await s.get(LlmModel, model.id)
        assert row.max_retries == DEFAULT_LLM_MAX_RETRIES
        actions = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
            .scalars()
            .all()
        )
    assert actions == []


@pytest.mark.asyncio
async def test_update_model_tool_refuses_out_of_range_with_the_same_sentence(session_factory):
    admin, provider, model = await _seed_committed(session_factory)
    result = await run_admin_tool(
        get_admin_tool("update_model"),
        {"provider_id": str(provider.id), "model_id": str(model.id), "max_retries": 21},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain()

    assert result.status == "error"
    assert result.error == "Retries before moving on must be between 0 and 20."
    async with session_factory() as s:
        row = await s.get(LlmModel, model.id)
        assert row.max_retries == DEFAULT_LLM_MAX_RETRIES
        actions = (
            (await s.execute(select(AdminAction).where(AdminAction.admin_user_id == admin.id)))
            .scalars()
            .all()
        )
    assert actions == []


@pytest.mark.asyncio
async def test_update_model_tool_refuses_output_retries_out_of_range(session_factory):
    admin, provider, model = await _seed_committed(session_factory)
    result = await run_admin_tool(
        get_admin_tool("update_model"),
        {"provider_id": str(provider.id), "model_id": str(model.id), "output_retries": 6},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain()

    assert result.status == "error"
    assert result.error == (
        "Output retries (times the model is re-asked for a usable reply) must be between 0 and 5."
    )
    async with session_factory() as s:
        row = await s.get(LlmModel, model.id)
        assert row.output_retries == DEFAULT_LLM_OUTPUT_RETRIES


@pytest.mark.asyncio
async def test_the_model_tools_describe_output_retries():
    for name in ("create_model", "update_model"):
        assert "output_retries (0-5, default 2" in get_admin_tool(name).description
    for name in ("list_models", "get_model"):
        assert "output_retries" in get_admin_tool(name).description


@pytest.mark.asyncio
async def test_create_model_tool_sets_retry_settings_after_confirm(session_factory):
    admin, provider, _ = await _seed_committed(session_factory)
    result = await run_admin_tool(
        get_admin_tool("create_model"),
        {
            "provider_id": str(provider.id),
            "model_identifier": "tool-made",
            "display_name": "Tool made",
            "max_retries": 0,
            "retry_wait_strategy": "fixed",
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirmed=True,
    )
    await _drain()

    assert result.status == "success", result
    async with session_factory() as s:
        row = await s.get(LlmModel, result.payload.id)
        assert row.max_retries == 0
        assert row.retry_wait_strategy == "fixed"
        assert row.retry_after_max_seconds == DEFAULT_RETRY_AFTER_MAX_SECONDS
        action = (
            await s.execute(
                select(AdminAction).where(
                    AdminAction.admin_user_id == admin.id,
                    AdminAction.action_type == AdminActionType.MODEL_CREATED.value,
                )
            )
        ).scalar_one()
    assert action.confirmed_payload["max_retries"] == 0
    assert action.confirmed_payload["retry_wait_strategy"] == "fixed"


# ---------------------------------------------------------------------------
# Max output tokens (migration 0148)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_max_output_tokens_defaults_to_null_and_round_trips_create_patch_clear(db):
    admin, provider, _ = await _seed(db)
    async with _client(admin) as client:
        plain = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={"model_identifier": "plain", "display_name": "Plain"},
        )
        capped = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={
                "model_identifier": "capped",
                "display_name": "Capped",
                "max_output_tokens": 8192,
            },
        )
        mid = capped.json()["id"]
        url = f"/api/admin/providers/{provider.id}/models/{mid}"
        fetched = await client.get(url)
        listed = await client.get(f"/api/admin/providers/{provider.id}/models")
        # Omitted: untouched. Explicit null: cleared (back to the provider's default).
        untouched = await client.patch(url, json={"display_name": "Capped 2"})
        cleared = await client.patch(url, json={"max_output_tokens": None})
        reset = await client.patch(url, json={"max_output_tokens": 1})
    assert plain.status_code == capped.status_code == 201
    assert plain.json()["max_output_tokens"] is None
    assert capped.json()["max_output_tokens"] == 8192
    assert fetched.json()["max_output_tokens"] == 8192
    listed_caps = {m["model_identifier"]: m["max_output_tokens"] for m in listed.json()}
    assert (listed_caps["plain"], listed_caps["capped"]) == (None, 8192)
    assert untouched.json()["max_output_tokens"] == 8192
    assert cleared.json()["max_output_tokens"] is None
    assert reset.json()["max_output_tokens"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -5, 1_000_001])
async def test_max_output_tokens_outside_its_bounds_is_a_structured_422(db, value):
    admin, provider, model = await _seed(db)
    async with _client(admin) as client:
        created = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={"model_identifier": "refused", "display_name": "R", "max_output_tokens": value},
        )
        patched = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"max_output_tokens": value},
        )
    for resp in (created, patched):
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert (detail["code"], detail["field"]) == ("out_of_range", "max_output_tokens")
        assert "1000000" in detail["message"]
    await db.refresh(model)
    assert model.max_output_tokens is None


@pytest.mark.asyncio
async def test_max_output_tokens_accepts_both_bounds_and_refuses_a_json_true(db):
    admin, provider, model = await _seed(db)
    url = f"/api/admin/providers/{provider.id}/models/{model.id}"
    async with _client(admin) as client:
        low = await client.patch(url, json={"max_output_tokens": 1})
        high = await client.patch(url, json={"max_output_tokens": 1_000_000})
        boolean = await client.patch(url, json={"max_output_tokens": True})
    assert (low.status_code, high.status_code) == (200, 200)
    assert boolean.status_code == 422  # StrictInt: never coerced to 1


@pytest.mark.asyncio
async def test_resolve_model_sends_the_stored_cap_and_a_cleared_cap_is_omitted(db):
    from backend.tests.integration.test_thinking_level import (
        _make_credential,
        _make_model,
        _make_provider,
    )

    provider = await _make_provider(db, name=f"openai-{uuid.uuid4()}")
    await _make_credential(db, provider.id, "sk-test-key")
    capped = await _make_model(db, provider.id, model_identifier="capped")
    capped.max_output_tokens = 4096
    bare = await _make_model(db, provider.id, model_identifier="bare")
    await db.flush()
    from backend.providers.registry import resolve_model

    assert (await resolve_model(capped.id, db)).settings == {"max_tokens": 4096}
    assert (await resolve_model(bare.id, db)).settings is None
    # An admin edit clears the cache, so the next resolve reads the new value.
    capped.max_output_tokens = None
    await db.flush()
    clear_model_cache()
    assert (await resolve_model(capped.id, db)).settings is None


# ---------------------------------------------------------------------------
# Max output tokens against the model's own limits
# ---------------------------------------------------------------------------


async def _seed_anthropic(db: AsyncSession, identifier: str, **model_cols):
    admin = _new_admin()
    provider = LlmProvider(
        kind="anthropic", name=f"anthropic-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add_all([admin, provider])
    await db.flush()
    model = LlmModel(
        provider_id=provider.id, model_identifier=identifier, display_name="A", **model_cols
    )
    db.add(model)
    await db.flush()
    return admin, provider, model


def _cap_refusal(resp) -> str:
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert (detail["code"], detail["field"]) == ("out_of_range", "max_output_tokens")
    return detail["message"]


@pytest.mark.asyncio
async def test_a_cap_at_or_above_the_context_window_is_refused_on_create_and_patch(db):
    admin, provider, model = await _seed(db)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        created = await client.post(
            base,
            json={
                "model_identifier": "w",
                "display_name": "W",
                "context_window": 8000,
                "max_output_tokens": 8000,
            },
        )
        ok = await client.post(
            base,
            json={
                "model_identifier": "w2",
                "display_name": "W2",
                "context_window": 8000,
                "max_output_tokens": 7999,
            },
        )
        # Patch: the cap against the stored window, then the window against the stored cap.
        await client.patch(f"{base}/{model.id}", json={"context_window": 8000})
        cap_patch = await client.patch(f"{base}/{model.id}", json={"max_output_tokens": 9000})
        await client.patch(f"{base}/{model.id}", json={"max_output_tokens": 4000})
        window_patch = await client.patch(f"{base}/{model.id}", json={"context_window": 4000})
    assert "context window (8000)" in _cap_refusal(created)
    assert ok.status_code == 201
    assert "context window" in _cap_refusal(cap_patch)
    assert "context window (4000)" in _cap_refusal(window_patch)
    await db.refresh(model)
    assert (model.context_window, model.max_output_tokens) == (8000, 4000)


@pytest.mark.asyncio
async def test_an_anthropic_cap_must_exceed_the_thinking_budget(db):
    # claude-sonnet-4-5: budgeted thinking ("high" = 16384 budget tokens).
    admin, provider, model = await _seed_anthropic(db, "claude-sonnet-4-5")
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        created = await client.post(
            base,
            json={
                "model_identifier": "claude-sonnet-4-5",
                "display_name": "C",
                "thinking_level": "high",
                "max_output_tokens": 16384,
            },
        )
        ok = await client.post(
            base,
            json={
                "model_identifier": "claude-sonnet-4-5",
                "display_name": "C2",
                "thinking_level": "high",
                "max_output_tokens": 16385,
            },
        )
        off = await client.post(
            base,
            json={
                "model_identifier": "claude-sonnet-4-5",
                "display_name": "C3",
                "thinking_level": "off",
                "max_output_tokens": 1000,
            },
        )
        # A stored cap, then a thinking level whose budget it no longer clears.
        await client.patch(f"{base}/{model.id}", json={"max_output_tokens": 5000})
        raised = await client.patch(f"{base}/{model.id}", json={"thinking_level": "high"})
        lowered = await client.patch(f"{base}/{model.id}", json={"thinking_level": "low"})
    assert "thinking budget of 16384" in _cap_refusal(created)
    assert (ok.status_code, off.status_code) == (201, 201)
    assert "thinking budget of 16384" in _cap_refusal(raised)
    assert lowered.status_code == 200  # low = 2048 < 5000


@pytest.mark.asyncio
async def test_the_thinking_budget_rule_does_not_apply_to_adaptive_or_other_providers(db):
    # claude-sonnet-5 thinks adaptively (no budget); an OpenAI-style provider has none either.
    admin, provider, _ = await _seed_anthropic(db, "claude-sonnet-5")
    _, other, _ = await _seed(db)
    async with _client(admin) as client:
        adaptive = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={
                "model_identifier": "claude-sonnet-5",
                "display_name": "S",
                "thinking_level": "xhigh",
                "max_output_tokens": 100,
            },
        )
        plain = await client.post(
            f"/api/admin/providers/{other.id}/models",
            json={
                "model_identifier": "o",
                "display_name": "O",
                "thinking_level": "xhigh",
                "max_output_tokens": 100,
            },
        )
    assert (adaptive.status_code, plain.status_code) == (201, 201)
