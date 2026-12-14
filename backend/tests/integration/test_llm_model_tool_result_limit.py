"""A model's optional "Max tool result size": the column through
the REST routes (create / patch / clear / bounds / the context-window ceiling,
each a structured 422 naming ``max_tool_result_chars``), the Admin Assistant's
model tools, and the limit the registry tags a built model with."""

from __future__ import annotations

import uuid

import pytest

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.constants import (
    TOOL_RESULT_AUTO_MAX_CHARS,
    TOOL_RESULT_AUTO_MIN_CHARS,
    TOOL_RESULT_AUTO_NO_WINDOW_CHARS,
)
from backend.providers.labels import model_label
from backend.providers.registry import clear_model_cache, resolve_model
from backend.tests.integration.test_llm_model_retry_settings import (
    _clear_model_cache,  # noqa: F401 - autouse module fixture
    _client,
    _drain,
    _seed,
)
from backend.tests.integration.test_llm_model_retry_settings import db as _retry_db

db = _retry_db  # the same per-test transactional session fixture


@pytest.mark.asyncio
async def test_defaults_to_null_and_round_trips_create_patch_clear(db):
    admin, provider, _ = await _seed(db)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        plain = await client.post(base, json={"model_identifier": "p", "display_name": "P"})
        capped = await client.post(
            base,
            json={"model_identifier": "c", "display_name": "C", "max_tool_result_chars": 20000},
        )
        url = f"{base}/{capped.json()['id']}"
        untouched = await client.patch(url, json={"display_name": "C2"})
        cleared = await client.patch(url, json={"max_tool_result_chars": None})
        reset = await client.patch(url, json={"max_tool_result_chars": 1024})
        fetched = await client.get(url)
    assert plain.json()["max_tool_result_chars"] is None
    assert capped.json()["max_tool_result_chars"] == 20000
    assert untouched.json()["max_tool_result_chars"] == 20000
    assert cleared.json()["max_tool_result_chars"] is None
    assert reset.json()["max_tool_result_chars"] == 1024 == fetched.json()["max_tool_result_chars"]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 1023, 4 * 1024 * 1024 + 1])
async def test_outside_its_bounds_is_a_structured_422(db, value):
    admin, provider, model = await _seed(db)
    async with _client(admin) as client:
        created = await client.post(
            f"/api/admin/providers/{provider.id}/models",
            json={"model_identifier": "r", "display_name": "R", "max_tool_result_chars": value},
        )
        patched = await client.patch(
            f"/api/admin/providers/{provider.id}/models/{model.id}",
            json={"max_tool_result_chars": value},
        )
    for resp in (created, patched):
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert (detail["code"], detail["field"]) == ("out_of_range", "max_tool_result_chars")
        assert "4194304" in detail["message"]
    await db.refresh(model)
    assert model.max_tool_result_chars is None


@pytest.mark.asyncio
async def test_accepts_both_bounds_and_refuses_a_json_true(db):
    admin, provider, model = await _seed(db)
    url = f"/api/admin/providers/{provider.id}/models/{model.id}"
    async with _client(admin) as client:
        low = await client.patch(url, json={"max_tool_result_chars": 1024})
        high = await client.patch(url, json={"max_tool_result_chars": 4 * 1024 * 1024})
        boolean = await client.patch(url, json={"max_tool_result_chars": True})
    assert (low.status_code, high.status_code) == (200, 200)
    assert boolean.status_code == 422


@pytest.mark.asyncio
async def test_a_limit_at_or_above_the_context_window_in_characters_is_refused(db):
    admin, provider, model = await _seed(db)
    base = f"/api/admin/providers/{provider.id}/models"
    async with _client(admin) as client:
        # 2,000 tokens = 8,000 characters.
        created = await client.post(
            base,
            json={
                "model_identifier": "w",
                "display_name": "W",
                "context_window": 2000,
                "max_tool_result_chars": 8000,
            },
        )
        ok = await client.post(
            base,
            json={
                "model_identifier": "w2",
                "display_name": "W2",
                "context_window": 2000,
                "max_tool_result_chars": 7999,
            },
        )
        await client.patch(f"{base}/{model.id}", json={"context_window": 2000})
        limit_patch = await client.patch(f"{base}/{model.id}", json={"max_tool_result_chars": 9000})
        await client.patch(f"{base}/{model.id}", json={"max_tool_result_chars": 4000})
        window_patch = await client.patch(f"{base}/{model.id}", json={"context_window": 1000})
    for resp in (created, limit_patch, window_patch):
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert (detail["code"], detail["field"]) == ("out_of_range", "max_tool_result_chars")
        assert "context window" in detail["message"]
    assert ok.status_code == 201
    await db.refresh(model)
    assert (model.context_window, model.max_tool_result_chars) == (2000, 4000)


@pytest.mark.asyncio
async def test_the_admin_assistants_tools_read_and_write_it(db):
    admin, provider, model = await _seed(db)

    async def approve(tool, args):
        return True

    got = await run_admin_tool(
        get_admin_tool("get_model"),
        {"provider_id": str(provider.id), "model_id": str(model.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert got.payload.model_dump(mode="json")["max_tool_result_chars"] is None
    updated = await run_admin_tool(
        get_admin_tool("update_model"),
        {
            "provider_id": str(provider.id),
            "model_id": str(model.id),
            "max_tool_result_chars": 30000,
        },
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=approve,
    )
    refused = await run_admin_tool(
        get_admin_tool("update_model"),
        {"provider_id": str(provider.id), "model_id": str(model.id), "max_tool_result_chars": 5},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=approve,
    )
    cleared = await run_admin_tool(
        get_admin_tool("update_model"),
        {"provider_id": str(provider.id), "model_id": str(model.id), "max_tool_result_chars": None},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=approve,
    )
    await _drain()
    assert updated.status == "success" and updated.payload.max_tool_result_chars == 30000
    assert refused.status != "success"
    assert cleared.status == "success" and cleared.payload.max_tool_result_chars is None


@pytest.mark.asyncio
async def test_resolve_model_tags_the_model_with_its_resolved_limit(db):
    from backend.tests.integration.test_thinking_level import (
        _make_credential,
        _make_model,
        _make_provider,
    )

    provider = await _make_provider(db, name=f"openai-{uuid.uuid4()}")
    await _make_credential(db, provider.id, "sk-test-key")
    no_window = await _make_model(db, provider.id, model_identifier="a")
    small = await _make_model(db, provider.id, model_identifier="b")
    small.context_window = 8_000  # 5% = 400 tokens = 1,600 chars -> clamped up
    mid = await _make_model(db, provider.id, model_identifier="c")
    mid.context_window = 200_000  # 5% = 10,000 tokens = 40,000 chars
    big = await _make_model(db, provider.id, model_identifier="d")
    big.context_window = 1_000_000  # -> clamped down
    overridden = await _make_model(db, provider.id, model_identifier="e")
    overridden.context_window = 200_000
    overridden.max_tool_result_chars = 5_000
    await db.flush()
    clear_model_cache()
    limits = {
        m.model_identifier: model_label(await resolve_model(m.id, db)).tool_result_chars
        for m in (no_window, small, mid, big, overridden)
    }
    assert limits == {
        "a": TOOL_RESULT_AUTO_NO_WINDOW_CHARS,
        "b": TOOL_RESULT_AUTO_MIN_CHARS,
        "c": 40_000,
        "d": TOOL_RESULT_AUTO_MAX_CHARS,
        "e": 5_000,
    }
