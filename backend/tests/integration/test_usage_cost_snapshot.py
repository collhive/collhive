"""The cost snapshot is computed when the turn's ``audit_tool_calls``
row is created and written in that same INSERT - from each call's tokens and
the model's prices at that moment. The table is append-only: no UPDATE is ever
issued for the cost, and a later price change leaves old rows alone."""

from __future__ import annotations

import os
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
)
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.services.usage_cost import ModelPrice, UsageCost, compute_usage_cost
from backend.telemetry.writer import _insert_audit_event

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


async def _commit(*objs):
    engine = create_async_engine(ASYNC_URL)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        s.add_all(objs)
        await s.commit()
    await engine.dispose()


async def _make_user() -> uuid.UUID:
    user = User(
        email=f"u-{uuid.uuid4()}@test.com",
        display_name="U",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    await _commit(user)
    return user.id


async def _make_model(input_price, output_price) -> uuid.UUID:
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    await _commit(provider)
    model = LlmModel(
        provider_id=provider.id,
        model_identifier=f"m-{uuid.uuid4().hex[:8]}",
        display_name="Priced",
        cost_per_1k_input_tokens=input_price,
        cost_per_1k_output_tokens=output_price,
    )
    await _commit(model)
    return model.id


async def _set_price(model_id, input_price, output_price) -> None:
    engine = create_async_engine(ASYNC_URL)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE llm_models SET cost_per_1k_input_tokens = :i, "
                "cost_per_1k_output_tokens = :o WHERE id = :id"
            ),
            {"i": input_price, "o": output_price, "id": model_id},
        )
    await engine.dispose()


async def _row(event_id) -> AuditEvent:
    engine = create_async_engine(ASYNC_URL)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        row = (await s.execute(select(AuditEvent).where(AuditEvent.id == event_id))).scalar_one()
    await engine.dispose()
    return row


def _usage(*calls) -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "requests": len(calls), "calls": list(calls)}


def _call(model_id, i, o, purpose="tool_loop", **extra) -> dict:
    return {
        "agent_purpose": purpose,
        "model_id": str(model_id) if model_id else None,
        "model": "Priced",
        "role": "primary",
        "input_tokens": i,
        "output_tokens": o,
        "requests": 1,
        **extra,
    }


async def _insert(user_id, token_usage, **kw) -> uuid.UUID:
    event_id = uuid.uuid4()
    await _insert_audit_event(
        event_id=event_id,
        user_id=user_id,
        user_role="user",
        status=AuditStatus.SUCCESS,
        token_usage=token_usage,
        **kw,
    )
    return event_id


@pytest.mark.asyncio
async def test_the_row_is_created_with_the_priced_cost_and_details():
    user_id = await _make_user()
    model_id = await _make_model(Decimal("0.003"), Decimal("0.015"))
    usage = _usage(_call(model_id, 2000, 1000), _call(model_id, 1000, 0, purpose="route"))

    eid = await _insert(user_id, usage)

    row = await _row(eid)
    assert row.cost_usd == Decimal("0.02400000")
    assert row.cost_partial is False
    assert [d["purpose"] for d in row.cost_details] == ["tool_loop", "route"]
    assert row.cost_details[0]["cost"] == "0.02100000"
    assert row.token_usage == usage


@pytest.mark.asyncio
async def test_a_later_price_change_never_rewrites_an_old_row():
    user_id = await _make_user()
    model_id = await _make_model(Decimal("0.001"), Decimal("0.001"))
    usage = _usage(_call(model_id, 1000, 1000))
    first = await _insert(user_id, usage)

    await _set_price(model_id, Decimal("0.010"), Decimal("0.010"))
    second = await _insert(user_id, usage)

    assert (await _row(first)).cost_usd == Decimal("0.00200000")
    assert (await _row(second)).cost_usd == Decimal("0.02000000")
    assert (await _row(first)).cost_usd == Decimal("0.00200000")


@pytest.mark.asyncio
async def test_an_unpriced_model_and_unmeasured_usage_mark_the_row_partial():
    user_id = await _make_user()
    priced = await _make_model(Decimal("0.001"), Decimal("0.001"))
    unpriced = await _make_model(None, None)

    eid = await _insert(
        user_id, _usage(_call(priced, 1000, 0), _call(unpriced, 500, 500, purpose="route"))
    )
    row = await _row(eid)
    assert row.cost_usd == Decimal("0.00100000")
    assert row.cost_partial is True
    assert row.cost_details[1]["cost"] is None

    eid = await _insert(user_id, _usage(_call(priced, 1000, 0, unmeasured_requests=1)))
    row = await _row(eid)
    assert row.cost_partial is True
    assert row.cost_usd == Decimal("0.00100000")


@pytest.mark.asyncio
async def test_a_row_without_usage_has_no_snapshot():
    user_id = await _make_user()
    row = await _row(await _insert(user_id, None))
    assert (row.cost_usd, row.cost_partial, row.cost_details) == (None, None, None)


@pytest.mark.asyncio
async def test_a_precomputed_snapshot_is_stored_as_given():
    """The chat turn computes the snapshot once - for the `response` frame - and
    hands it to the writer, so the frame and the row can never differ."""
    user_id = await _make_user()
    model_id = await _make_model(Decimal("0.5"), Decimal("0.5"))
    usage = _usage(_call(model_id, 1000, 0))
    given: UsageCost = compute_usage_cost(
        usage, {str(model_id): ModelPrice(Decimal("0.001"), Decimal("0.001"))}
    )

    row = await _row(await _insert(user_id, usage, usage_cost=given))

    assert row.cost_usd == Decimal("0.00100000")  # not the 0.5 the table holds now


@pytest.mark.asyncio
async def test_the_cost_is_written_by_the_insert_and_never_updated():
    user_id = await _make_user()
    model_id = await _make_model(Decimal("0.001"), Decimal("0.001"))
    statements: list[str] = []

    def spy(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", spy)
    try:
        eid = await _insert(user_id, _usage(_call(model_id, 1000, 1000)))
    finally:
        event.remove(Engine, "before_cursor_execute", spy)

    on_audit = [
        s for s in statements if "audit_tool_calls" in s and "audit_tool_call_steps" not in s
    ]
    assert any(s.lstrip().upper().startswith("INSERT") and "cost_usd" in s for s in on_audit)
    assert not [s for s in on_audit if s.lstrip().upper().startswith(("UPDATE", "DELETE"))]
    assert (await _row(eid)).cost_usd == Decimal("0.00200000")


@pytest.mark.asyncio
async def test_a_failing_price_lookup_never_costs_the_audit_row(monkeypatch):
    from backend.services import audit as audit_service

    async def boom(*_a, **_k):
        raise RuntimeError("prices unavailable")

    monkeypatch.setattr(audit_service, "snapshot_of", boom)
    user_id = await _make_user()
    model_id = await _make_model(Decimal("0.001"), Decimal("0.001"))
    row = await _row(await _insert(user_id, _usage(_call(model_id, 1, 1))))
    assert row.cost_usd is None
    assert row.token_usage is not None
