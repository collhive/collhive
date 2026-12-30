"""The estimated-cost metric of the Audit Stats Explorer
(``POST /api/admin/audit/stats/query``) - next to the token metrics, over the
cost snapshot ``audit_tool_calls`` stores, groupable by user, persona and (per
model call) by model, for any period. Money is returned as a decimal string,
never a float."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.models.governance import AuditEvent
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_audit_stats import (
    ASYNC_URL,
    _default_time_range,
    _make_admin_user,
    _make_app,
    _make_llm_model,
    _make_regular_user,
)

URL = "/api/admin/audit/stats/query"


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


def _call(model, purpose, i, o, cost, partial=None):
    return {
        "purpose": purpose,
        "model_id": str(model.id) if model else None,
        "model": model.display_name if model else None,
        "role": "primary",
        "input_tokens": i,
        "output_tokens": o,
        "cost": cost,
        "partial_reason": partial,
    }


async def _row(db, user, *, details, persona="p1", timestamp=None, snapshot=True, **kw):
    total_in = sum(d["input_tokens"] for d in details)
    total_out = sum(d["output_tokens"] for d in details)
    cost = sum((Decimal(d["cost"]) for d in details if d["cost"] is not None), Decimal(0))
    event = AuditEvent(
        timestamp=timestamp or datetime.now(UTC),
        user_id=user.id,
        user_role="user",
        skill_group=persona,
        status="success",
        token_usage={
            "input_tokens": total_in,
            "output_tokens": total_out,
            "requests": len(details),
            "calls": [
                {
                    "agent_purpose": d["purpose"],
                    "input_tokens": d["input_tokens"],
                    "output_tokens": d["output_tokens"],
                }
                for d in details
            ],
        },
        cost_usd=cost if snapshot else None,
        cost_partial=any(d["partial_reason"] for d in details) if snapshot else None,
        cost_details=details if snapshot else None,
        **kw,
    )
    db.add(event)
    await db.flush()
    return event


async def _query(db, admin, body) -> tuple[int, dict]:
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(URL, json={"time_range": _default_time_range(), **body})
    return resp.status_code, resp.json()


@pytest.mark.asyncio
async def test_sum_cost_usd_totals_the_snapshot_and_is_a_decimal_string(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    m = await _make_llm_model(db)
    await _row(db, user, details=[_call(m, "tool_loop", 1000, 100, "0.01200000")])
    await _row(db, user, details=[_call(m, "tool_loop", 500, 50, "0.00300000")])

    code, data = await _query(db, admin, {"metric": "sum_cost_usd"})

    assert code == 200, data
    assert data["columns"] == ["sum_cost_usd"]
    value = data["rows"][0][0]
    assert isinstance(value, str)
    assert Decimal(value) == Decimal("0.015")


@pytest.mark.asyncio
async def test_cost_by_user_and_by_persona(db):
    admin = await _make_admin_user(db)
    a = await _make_regular_user(db, display_name="Alice")
    b = await _make_regular_user(db, display_name="Bob")
    m = await _make_llm_model(db)
    await _row(db, a, persona="Sales", details=[_call(m, "tool_loop", 1, 1, "0.10000000")])
    await _row(db, a, persona="Ops", details=[_call(m, "tool_loop", 1, 1, "0.02000000")])
    await _row(db, b, persona="Sales", details=[_call(m, "tool_loop", 1, 1, "0.30000000")])

    _, by_user = await _query(db, admin, {"metric": "sum_cost_usd", "dimensions": ["user"]})
    assert {r[0]: Decimal(r[1]) for r in by_user["rows"]} == {
        "Alice": Decimal("0.12"),
        "Bob": Decimal("0.30"),
    }

    _, by_persona = await _query(
        db, admin, {"metric": "sum_cost_usd", "dimensions": ["skill_group"]}
    )
    assert {r[0]: Decimal(r[1]) for r in by_persona["rows"]} == {
        "Sales": Decimal("0.40"),
        "Ops": Decimal("0.02"),
    }


@pytest.mark.asyncio
async def test_cost_by_model_splits_one_turn_across_the_models_it_called(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    big = await _make_llm_model(db, display_name="Big")
    small = await _make_llm_model(db, display_name="Small")
    await _row(
        db,
        user,
        details=[
            _call(big, "tool_loop", 2000, 1000, "0.02100000"),
            _call(small, "route", 1000, 100, "0.00120000"),
        ],
    )
    await _row(db, user, details=[_call(small, "tool_loop", 100, 10, "0.00010000")])

    _, cost = await _query(db, admin, {"metric": "sum_cost_usd", "dimensions": ["model"]})
    assert {r[0]: Decimal(r[1]) for r in cost["rows"]} == {
        "Big": Decimal("0.021"),
        "Small": Decimal("0.0013"),
    }

    _, tokens = await _query(db, admin, {"metric": "sum_total_tokens", "dimensions": ["model"]})
    assert {r[0]: int(r[1]) for r in tokens["rows"]} == {"Big": 3000, "Small": 1210}

    _, calls = await _query(db, admin, {"metric": "count", "dimensions": ["model"]})
    assert {r[0]: int(r[1]) for r in calls["rows"]} == {"Big": 1, "Small": 2}


@pytest.mark.asyncio
async def test_model_dimension_puts_rows_without_a_snapshot_under_no_model(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    m = await _make_llm_model(db, display_name="Big")
    await _row(db, user, details=[_call(m, "tool_loop", 10, 5, "0.00100000")])
    await _row(db, user, details=[_call(None, "tool_loop", 700, 300, None)], snapshot=False)

    _, data = await _query(db, admin, {"metric": "sum_total_tokens", "dimensions": ["model"]})

    assert {r[0]: int(r[1]) for r in data["rows"]} == {"Big": 15, None: 1000}


@pytest.mark.asyncio
async def test_model_dimension_refuses_metrics_that_are_not_per_call(db):
    admin = await _make_admin_user(db)
    for metric in ("avg_latency", "success_rate", "distinct_users"):
        code, data = await _query(db, admin, {"metric": metric, "dimensions": ["model"]})
        assert code == 400, (metric, data)


@pytest.mark.asyncio
async def test_model_cannot_be_a_filter(db):
    admin = await _make_admin_user(db)
    code, _ = await _query(
        db,
        admin,
        {
            "metric": "sum_cost_usd",
            "filters": [{"field": "model", "op": "eq", "value": "x"}],
        },
    )
    assert code == 400


@pytest.mark.asyncio
async def test_the_period_bounds_the_cost(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    m = await _make_llm_model(db)
    now = datetime.now(UTC)
    await _row(db, user, details=[_call(m, "tool_loop", 1, 1, "0.50000000")], timestamp=now)
    await _row(
        db,
        user,
        details=[_call(m, "tool_loop", 1, 1, "0.20000000")],
        timestamp=now - timedelta(days=40),
    )
    wide = {
        "start": (now - timedelta(days=60)).isoformat(),
        "end": (now + timedelta(hours=1)).isoformat(),
    }
    app = _make_app(admin, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        week = await client.post(
            URL,
            json={
                "metric": "sum_cost_usd",
                "time_range": {
                    "start": (now - timedelta(days=7)).isoformat(),
                    "end": (now + timedelta(hours=1)).isoformat(),
                },
            },
        )
        everything = await client.post(URL, json={"metric": "sum_cost_usd", "time_range": wide})
    assert Decimal(week.json()["rows"][0][0]) == Decimal("0.5")
    assert Decimal(everything.json()["rows"][0][0]) == Decimal("0.7")


@pytest.mark.asyncio
async def test_count_cost_partial_counts_partial_snapshots_and_rows_without_one(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    m = await _make_llm_model(db)
    await _row(db, user, details=[_call(m, "tool_loop", 1, 1, "0.1")])  # complete
    await _row(db, user, details=[_call(m, "tool_loop", 1, 1, None, "unpriced")])  # partial
    await _row(db, user, details=[_call(m, "tool_loop", 1, 1, "0.1", "unmeasured")])  # partial
    await _row(db, user, details=[_call(None, "tool_loop", 1, 1, None)], snapshot=False)  # old

    _, data = await _query(db, admin, {"metric": "count_cost_partial"})

    assert data["columns"] == ["count_cost_partial"]
    assert int(data["rows"][0][0]) == 3


@pytest.mark.asyncio
async def test_a_row_with_no_usage_adds_no_cost_and_no_partial(db):
    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    db.add(AuditEvent(user_id=user.id, user_role="user", status="error", skill_group="p1"))
    await db.flush()

    _, cost = await _query(db, admin, {"metric": "sum_cost_usd"})
    _, partial = await _query(db, admin, {"metric": "count_cost_partial"})

    assert cost["rows"][0][0] is None
    assert int(partial["rows"][0][0]) == 0


@pytest.mark.asyncio
async def test_an_answer_checks_spend_counts_but_it_is_not_a_turn(db):
    """One turn plus one Answer check row, both priced: the turn-shaped metrics see one turn,
    the spend metrics (overall, by model, by persona) see both, and the Users page's month
    agrees with the analytics for that user."""
    import uuid

    from backend.services.usage_totals import month_usage_for_users

    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    turn_model = await _make_llm_model(db, display_name="Turn Model")
    check_model = await _make_llm_model(db, display_name="Check Model")
    await _row(
        db, user, persona="Sales", details=[_call(turn_model, "tool_loop", 1000, 100, "0.01000000")]
    )
    await _row(
        db, user, persona="Sales", answer_check_message_id=uuid.uuid4(),
        details=[_call(check_model, "answer_check", 400, 40, "0.00400000")],
    )  # fmt: skip

    _, count = await _query(db, admin, {"metric": "count"})
    assert count["rows"] == [[1]]
    _, users = await _query(db, admin, {"metric": "distinct_users"})
    assert users["rows"] == [[1]]
    _, success = await _query(db, admin, {"metric": "success_rate"})
    assert float(success["rows"][0][0]) == 1.0
    _, by_model_count = await _query(db, admin, {"metric": "count", "dimensions": ["model"]})
    # By model a count is a count of model CALLS: the check model's call shows beside its tokens.
    assert {r[0]: r[1] for r in by_model_count["rows"]} == {"Turn Model": 1, "Check Model": 1}

    _, cost = await _query(db, admin, {"metric": "sum_cost_usd"})
    assert Decimal(cost["rows"][0][0]) == Decimal("0.014")
    _, tokens = await _query(db, admin, {"metric": "sum_total_tokens"})
    assert int(tokens["rows"][0][0]) == 1540
    _, by_model = await _query(db, admin, {"metric": "sum_cost_usd", "dimensions": ["model"]})
    assert {r[0]: Decimal(r[1]) for r in by_model["rows"]} == {
        turn_model.display_name: Decimal("0.01"),
        check_model.display_name: Decimal("0.004"),
    }
    _, by_persona = await _query(
        db, admin, {"metric": "sum_cost_usd", "dimensions": ["skill_group"]}
    )
    assert {r[0]: Decimal(r[1]) for r in by_persona["rows"]} == {"Sales": Decimal("0.014")}

    month = (await month_usage_for_users(db, [user.id]))[user.id]
    assert month.cost_usd == Decimal(cost["rows"][0][0])
    assert month.tokens == int(tokens["rows"][0][0])


@pytest.mark.asyncio
async def test_a_prompt_improvements_spend_counts_but_it_is_not_a_turn(db):
    """One turn plus one Improve my prompt row, both priced: the turn-shaped metrics see one
    turn, the spend metrics (overall, by model) see both, and the Users page's month agrees
    with the analytics for that user."""
    from backend.services.usage_totals import month_usage_for_users

    admin = await _make_admin_user(db)
    user = await _make_regular_user(db)
    turn_model = await _make_llm_model(db, display_name="Turn Model")
    improve_model = await _make_llm_model(db, display_name="Improve Model")
    await _row(
        db, user, persona="Sales", details=[_call(turn_model, "tool_loop", 1000, 100, "0.01000000")]
    )
    await _row(
        db, user, persona=None, prompt_improvement=True,
        details=[_call(improve_model, "prompt_improvement", 300, 30, "0.00300000")],
    )  # fmt: skip

    _, count = await _query(db, admin, {"metric": "count"})
    assert count["rows"] == [[1]]
    _, users = await _query(db, admin, {"metric": "distinct_users"})
    assert users["rows"] == [[1]]
    _, success = await _query(db, admin, {"metric": "success_rate"})
    assert float(success["rows"][0][0]) == 1.0
    _, by_model_count = await _query(db, admin, {"metric": "count", "dimensions": ["model"]})
    assert {r[0]: r[1] for r in by_model_count["rows"]} == {"Turn Model": 1, "Improve Model": 1}

    _, cost = await _query(db, admin, {"metric": "sum_cost_usd"})
    assert Decimal(cost["rows"][0][0]) == Decimal("0.013")
    _, tokens = await _query(db, admin, {"metric": "sum_total_tokens"})
    assert int(tokens["rows"][0][0]) == 1430
    _, by_model = await _query(db, admin, {"metric": "sum_cost_usd", "dimensions": ["model"]})
    assert {r[0]: Decimal(r[1]) for r in by_model["rows"]} == {
        turn_model.display_name: Decimal("0.01"),
        improve_model.display_name: Decimal("0.003"),
    }

    month = (await month_usage_for_users(db, [user.id]))[user.id]
    assert month.cost_usd == Decimal(cost["rows"][0][0])
    assert month.tokens == int(tokens["rows"][0][0])

    # Spend by persona names the improvement's bucket; no row is left in an empty one. A filter
    # on that name finds the same rows.
    _, by_persona = await _query(
        db, admin, {"metric": "sum_cost_usd", "dimensions": ["skill_group"]}
    )
    assert {r[0]: Decimal(r[1]) for r in by_persona["rows"]} == {
        "Sales": Decimal("0.01"),
        "Prompt improvement": Decimal("0.003"),
    }
    _, filtered = await _query(
        db,
        admin,
        {
            "metric": "sum_cost_usd",
            "filters": [{"field": "skill_group", "op": "eq", "value": "Prompt improvement"}],
        },
    )
    assert Decimal(filtered["rows"][0][0]) == Decimal("0.003")
