"""A model's optional thinking budget in tokens: storage through
the REST routes, the save-time rules (unsupported provider, level off, Max
output tokens), the support flag the admin form reads, the Admin Assistant's
model tools, and the settings a resolved model is built with."""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.db.constants import AdminActionType
from backend.db.models.governance import AdminAction
from backend.db.models.providers import LlmModel, LlmProvider
from backend.providers.registry import clear_model_cache, resolve_model
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_llm_model_retry_settings import (
    ASYNC_URL,
    _client,
    _drain,
    _new_admin,
)

GEMINI = "gemini-2.5-flash"
BUDGETED = "claude-sonnet-4-5"  # Anthropic, budgeted thinking
ADAPTIVE = "claude-sonnet-5"  # Anthropic, adaptive thinking: no budget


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


@pytest.fixture(autouse=True)
def _clear_model_cache():
    clear_model_cache()
    yield
    clear_model_cache()


async def _seed(db: AsyncSession, kind: str, identifier: str, **cols):
    admin = _new_admin()
    provider = LlmProvider(kind=kind, name=f"p-{uuid.uuid4()}", base_url="https://example.com")
    db.add_all([admin, provider])
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier=identifier, display_name="M", **cols)
    db.add(model)
    await db.flush()
    return admin, provider, model


def _refusal(resp, code: str, field: str) -> str:
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert (detail["code"], detail["field"]) == (code, field), detail
    return detail["message"]


def _body(identifier: str, **extra) -> dict:
    return {"model_identifier": identifier, "display_name": f"D-{uuid.uuid4().hex[:6]}", **extra}


@pytest.mark.asyncio
async def test_defaults_to_null_and_round_trips_create_patch_clear(db):
    admin, provider, model = await _seed(db, "google", GEMINI)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        plain = await client.post(base, json=_body("gemini-a"))
        budgeted = await client.post(base, json=_body("gemini-b", thinking_budget_tokens=2048))
        patched = await client.patch(f"{base}/{model.id}", json={"thinking_budget_tokens": 512})
        untouched = await client.patch(f"{base}/{model.id}", json={"display_name": "X"})
        cleared = await client.patch(f"{base}/{model.id}", json={"thinking_budget_tokens": None})
        listed = await client.get(base)
    assert plain.json()["thinking_budget_tokens"] is None
    assert budgeted.json()["thinking_budget_tokens"] == 2048
    assert patched.json()["thinking_budget_tokens"] == 512
    assert untouched.json()["thinking_budget_tokens"] == 512
    assert cleared.json()["thinking_budget_tokens"] is None
    assert {m["model_identifier"] for m in listed.json()} >= {"gemini-a", "gemini-b", GEMINI}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "identifier", "supported"),
    [
        ("google", GEMINI, True),
        ("openrouter", "anthropic/claude-sonnet-4.5", True),
        ("anthropic", BUDGETED, True),
        ("anthropic", ADAPTIVE, False),
        ("openai", "gpt-5", False),
        ("vllm", "m", False),
    ],
)
async def test_the_response_says_whether_the_model_takes_a_budget(db, kind, identifier, supported):
    admin, provider, model = await _seed(db, kind, identifier)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        got = (await client.get(f"{base}/{model.id}")).json()
        listed = (await client.get(base)).json()
    assert got["thinking_budget_supported"] is supported
    assert listed[0]["thinking_budget_supported"] is supported
    assert (got["thinking_budget_unsupported_reason"] is None) is supported
    if not supported:
        assert got["thinking_budget_unsupported_reason"]


@pytest.mark.asyncio
async def test_the_provider_kinds_list_says_which_kinds_take_a_budget(db):
    admin, *_ = await _seed(db, "google", GEMINI)
    async with _client(admin) as client:
        listed = (await client.get("/api/admin/providers/kinds")).json()
    kinds = {k["kind"]: k["thinking_budget"] for k in listed}
    reasons = {k["kind"]: k["thinking_budget_unsupported_reason"] for k in listed}
    assert kinds["google"] == "always"
    assert kinds["openrouter"] == "always"
    assert kinds["anthropic"] == "per_model"
    assert kinds["openai"] == "never"
    assert kinds["vllm"] == "never"
    assert set(kinds.values()) == {"always", "per_model", "never"}
    assert reasons["openai"] == "This provider takes a thinking level only."
    assert reasons["google"] is None and reasons["anthropic"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "identifier"), [("openai", "gpt-5"), ("ollama", "m"), ("anthropic", ADAPTIVE)]
)
async def test_a_budget_on_an_unsupported_model_is_a_structured_422(db, kind, identifier):
    admin, provider, model = await _seed(db, kind, identifier)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        created = await client.post(base, json=_body(identifier, thinking_budget_tokens=4096))
        patched = await client.patch(f"{base}/{model.id}", json={"thinking_budget_tokens": 4096})
        cleared = await client.patch(f"{base}/{model.id}", json={"thinking_budget_tokens": None})
    for resp in (created, patched):
        message = _refusal(resp, "thinking_budget_unsupported", "thinking_budget_tokens")
        assert "thinking level only" in message
    assert cleared.status_code == 200  # clearing is always allowed
    await db.refresh(model)
    assert model.thinking_budget_tokens is None


@pytest.mark.asyncio
async def test_a_budget_with_thinking_off_is_refused_whichever_is_set_last(db):
    admin, provider, model = await _seed(db, "google", GEMINI)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        created = await client.post(
            base, json=_body("o", thinking_level="off", thinking_budget_tokens=1000)
        )
        await client.patch(f"{base}/{model.id}", json={"thinking_level": "off"})
        budget_after_off = await client.patch(
            f"{base}/{model.id}", json={"thinking_budget_tokens": 1000}
        )
        await client.patch(
            f"{base}/{model.id}", json={"thinking_level": "low", "thinking_budget_tokens": 1000}
        )
        off_after_budget = await client.patch(f"{base}/{model.id}", json={"thinking_level": "off"})
        # Together in one patch, and clearing the budget lets off back in.
        both = await client.patch(
            f"{base}/{model.id}", json={"thinking_level": "off", "thinking_budget_tokens": 5}
        )
        clear_both = await client.patch(
            f"{base}/{model.id}", json={"thinking_level": "off", "thinking_budget_tokens": None}
        )
    for resp in (created, budget_after_off, off_after_budget, both):
        message = _refusal(resp, "thinking_off", "thinking_budget_tokens")
        assert message == "Thinking is off. Clear the thinking budget or pick a thinking level."
    assert clear_both.status_code == 200


@pytest.mark.asyncio
async def test_a_budget_with_no_level_or_any_level_but_off_is_accepted(db):
    admin, provider, _ = await _seed(db, "google", GEMINI)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        none = await client.post(base, json=_body("n", thinking_budget_tokens=10))
        high = await client.post(
            base, json=_body("h", thinking_level="high", thinking_budget_tokens=10)
        )
    assert (none.status_code, high.status_code) == (201, 201)


@pytest.mark.asyncio
async def test_max_output_tokens_must_exceed_the_budget_on_create_and_patch(db):
    admin, provider, model = await _seed(db, "google", GEMINI)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        equal = await client.post(
            base, json=_body("e", thinking_budget_tokens=4000, max_output_tokens=4000)
        )
        below = await client.post(
            base, json=_body("b", thinking_budget_tokens=4000, max_output_tokens=3000)
        )
        ok = await client.post(
            base, json=_body("ok", thinking_budget_tokens=4000, max_output_tokens=4001)
        )
        # Effective values after a patch: each side is checked against the stored other.
        await client.patch(
            f"{base}/{model.id}", json={"thinking_budget_tokens": 4000, "max_output_tokens": 5000}
        )
        lower_cap = await client.patch(f"{base}/{model.id}", json={"max_output_tokens": 4000})
        raise_budget = await client.patch(
            f"{base}/{model.id}", json={"thinking_budget_tokens": 5000}
        )
        lower_budget = await client.patch(
            f"{base}/{model.id}", json={"thinking_budget_tokens": 100}
        )
        clear_cap = await client.patch(f"{base}/{model.id}", json={"max_output_tokens": None})
    for resp in (equal, below, lower_cap, raise_budget):
        message = _refusal(resp, "out_of_range", "max_output_tokens")
        assert "must be larger than the thinking budget" in message
    assert ok.status_code == 201
    assert lower_budget.status_code == 200
    assert clear_cap.status_code == 200
    await db.refresh(model)
    assert (model.thinking_budget_tokens, model.max_output_tokens) == (100, None)


@pytest.mark.asyncio
async def test_an_anthropic_cap_is_checked_against_the_budget_not_the_level(db):
    # "high" alone would mean a 16384 budget; with a 2000 budget set, 5000 clears it.
    admin, provider, _ = await _seed(db, "anthropic", BUDGETED)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        ok = await client.post(
            base,
            json=_body(
                BUDGETED, thinking_level="high", thinking_budget_tokens=2000, max_output_tokens=5000
            ),
        )
        refused = await client.post(
            base,
            json=_body(
                BUDGETED, thinking_level="high", thinking_budget_tokens=6000, max_output_tokens=5000
            ),
        )
    assert ok.status_code == 201, ok.text
    assert "thinking budget" in _refusal(refused, "out_of_range", "max_output_tokens")


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -5, 1_000_001])
async def test_a_budget_outside_its_bounds_is_out_of_range(db, value):
    admin, provider, model = await _seed(db, "google", GEMINI)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        created = await client.post(base, json=_body("r", thinking_budget_tokens=value))
        patched = await client.patch(f"{base}/{model.id}", json={"thinking_budget_tokens": value})
    for resp in (created, patched):
        _refusal(resp, "out_of_range", "thinking_budget_tokens")


@pytest.mark.asyncio
async def test_an_anthropic_budget_below_the_providers_1024_floor_is_refused(db):
    admin, provider, _ = await _seed(db, "anthropic", BUDGETED)
    gemini_admin, gemini, _ = await _seed(db, "google", GEMINI)
    async with _client(admin) as client:
        low = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json=_body(BUDGETED, thinking_budget_tokens=1023),
        )
        floor = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json=_body(BUDGETED, thinking_budget_tokens=1024),
        )
        small_ok = await client.post(
            f"/api/admin/providers/{gemini.id}/models", json=_body("g", thinking_budget_tokens=128)
        )
    assert "at least 1024" in _refusal(low, "out_of_range", "thinking_budget_tokens")
    assert (floor.status_code, small_ok.status_code) == (201, 201)


@pytest.mark.asyncio
async def test_a_json_true_is_never_coerced_to_a_budget(db):
    admin, provider, model = await _seed(db, "google", GEMINI)
    async with _client(admin) as client:
        resp = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"thinking_budget_tokens": True},
        )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_resolve_model_sends_the_budget_and_not_the_level(db):
    from backend.tests.integration.test_thinking_level import _make_credential

    admin, provider, model = await _seed(
        db, "google", GEMINI, thinking_level="high", thinking_budget_tokens=3000
    )
    bare = LlmModel(
        provider_id=provider.id,
        model_identifier="gemini-bare",
        display_name="B",
        thinking_level="high",
    )
    db.add(bare)
    await _make_credential(db, provider.id, "k")
    await db.flush()
    assert (await resolve_model(model.id, db)).settings == {
        "google_thinking_config": {"include_thoughts": True, "thinking_budget": 3000}
    }
    assert (await resolve_model(bare.id, db)).settings == {"thinking": "high"}


# ---------------------------------------------------------------------------
# Admin Assistant tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_model_tool_sets_the_budget_after_confirm_and_audits(session_factory):
    from sqlalchemy import select

    async with session_factory() as s:
        admin = _new_admin()
        provider = LlmProvider(kind="google", name=f"g-{uuid.uuid4()}", base_url="https://e.com")
        s.add_all([admin, provider])
        await s.flush()
        model = LlmModel(provider_id=provider.id, model_identifier=GEMINI, display_name="M")
        s.add(model)
        await s.commit()
        for row in (admin, provider, model):
            await s.refresh(row)
    calls: list[str] = []

    async def approve(tool, args):
        calls.append(tool.name)
        return True

    result = await run_admin_tool(
        get_admin_tool("update_model"),
        {
            "provider_id": str(provider.id),
            "model_id": str(model.id),
            "thinking_budget_tokens": 2048,
            "max_output_tokens": 4096,
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=approve,
    )
    await _drain()
    assert calls == ["update_model"]
    assert result.status == "success", result
    assert result.payload.thinking_budget_tokens == 2048
    async with session_factory() as s:
        row = await s.get(LlmModel, model.id)
        assert row.thinking_budget_tokens == 2048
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
    assert actions[0].confirmed_payload["thinking_budget_tokens"] == 2048


@pytest.mark.asyncio
async def test_create_model_tool_refuses_a_budget_on_an_unsupported_provider(db):
    admin, provider, _ = await _seed(db, "openai", "gpt-5")

    async def approve(tool, args):
        return True

    result = await run_admin_tool(
        get_admin_tool("create_model"),
        {
            "provider_id": str(provider.id),
            "model_identifier": "gpt-x",
            "display_name": "X",
            "thinking_budget_tokens": 2048,
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=approve,
    )
    await _drain()
    assert result.status == "error"
    assert "thinking level only" in str(result.error)


def test_the_tool_descriptions_name_the_field():
    for name in ("create_model", "update_model"):
        assert "thinking_budget_tokens" in get_admin_tool(name).description
    for name in ("list_models", "get_model"):
        assert "thinking_budget_tokens" in get_admin_tool(name).description
