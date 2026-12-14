"""The estimated cost of a turn, computed from its per-call usage
and the models' prices at that moment (``backend.services.usage_cost``)."""

from __future__ import annotations

from decimal import Decimal

from backend.services.usage_cost import ModelPrice, compute_usage_cost

M1 = "11111111-1111-1111-1111-111111111111"
M2 = "22222222-2222-2222-2222-222222222222"


def _call(purpose, model_id, i, o, **extra):
    return {
        "agent_purpose": purpose,
        "model_id": model_id,
        "model": f"name-{(model_id or 'x')[:2]}",
        "input_tokens": i,
        "output_tokens": o,
        "requests": 1,
        **extra,
    }


def _usage(*calls):
    return {"input_tokens": 0, "output_tokens": 0, "requests": 0, "calls": list(calls)}


PRICES = {
    M1: ModelPrice(Decimal("0.003"), Decimal("0.015")),
    M2: ModelPrice(Decimal("0.001"), Decimal("0.002")),
}


def test_no_usage_gives_no_snapshot():
    assert compute_usage_cost(None, PRICES) is None
    assert compute_usage_cost({"calls": []}, PRICES) is None


def test_priced_call_costs_tokens_over_1000_times_the_rate():
    snap = compute_usage_cost(_usage(_call("tool_loop", M1, 2000, 1000)), PRICES)
    assert snap.cost_usd == Decimal("0.021")  # 2*0.003 + 1*0.015
    assert snap.partial is False
    assert snap.details[0]["cost"] == "0.02100000"
    assert snap.details[0]["input_tokens"] == 2000


def test_every_call_counts_backups_retries_regeneration_guard_and_routing():
    calls = [
        _call("route", M2, 1000, 100),
        _call("policy_guard", M2, 500, 10),
        _call("tool_loop", M1, 1000, 0, role="backup", backup_position=1),
        _call("tool_loop", M1, 1000, 1000, kind="regenerate"),
    ]
    snap = compute_usage_cost(_usage(*calls), PRICES)
    assert len(snap.details) == 4
    expected = (
        Decimal("0.001")
        + Decimal("0.0002")  # route
        + Decimal("0.0005")
        + Decimal("0.00002")  # guard
        + Decimal("0.003")  # backup
        + Decimal("0.018")  # regeneration
    )
    assert snap.cost_usd == expected
    assert snap.details[2]["role"] == "backup"
    assert snap.details[2]["backup_position"] == 1
    assert snap.details[3]["kind"] == "regenerate"


def test_unpriced_model_counts_tokens_and_marks_partial():
    unknown = "33333333-3333-3333-3333-333333333333"
    snap = compute_usage_cost(
        _usage(_call("tool_loop", M1, 1000, 0), _call("route", unknown, 700, 5)),
        {**PRICES, unknown: ModelPrice(None, None)},
    )
    assert snap.cost_usd == Decimal("0.003")
    assert snap.partial is True
    assert snap.details[1]["cost"] is None
    assert snap.details[1]["partial_reason"] == "unpriced"
    assert snap.details[1]["input_tokens"] == 700


def test_model_missing_from_the_price_map_or_without_an_id_is_unpriced():
    snap = compute_usage_cost(
        _usage(
            _call("tool_loop", None, 10, 10),
            _call("route", "44444444-4444-4444-4444-444444444444", 1, 1),
        ),
        PRICES,
    )
    assert snap.partial is True
    assert snap.cost_usd == Decimal("0")
    assert [d["partial_reason"] for d in snap.details] == ["unpriced", "unpriced"]


def test_half_priced_model_is_partial():
    half = "55555555-5555-5555-5555-555555555555"
    snap = compute_usage_cost(
        _usage(_call("tool_loop", half, 1000, 1000)), {half: ModelPrice(Decimal("0.001"), None)}
    )
    assert snap.cost_usd == Decimal("0.001")
    assert snap.partial is True


def test_unmeasured_requests_mark_partial_even_when_priced():
    snap = compute_usage_cost(
        _usage(_call("tool_loop", M1, 1000, 0, unmeasured_requests=2)), PRICES
    )
    assert snap.partial is True
    assert snap.details[0]["partial_reason"] == "unmeasured"
    assert snap.details[0]["unmeasured_requests"] == 2
    assert snap.cost_usd == Decimal("0.003")


def test_title_generation_is_excluded():
    snap = compute_usage_cost(
        _usage(_call("title_generation", M1, 5000, 5000), _call("tool_loop", M2, 1000, 0)), PRICES
    )
    assert len(snap.details) == 1
    assert snap.cost_usd == Decimal("0.001")


def test_zero_price_is_a_price():
    snap = compute_usage_cost(
        _usage(_call("tool_loop", M1, 1000, 1000)), {M1: ModelPrice(Decimal(0), Decimal(0))}
    )
    assert snap.partial is False
    assert snap.cost_usd == Decimal("0")


def test_missing_token_fields_are_zero():
    snap = compute_usage_cost(_usage({"agent_purpose": "route", "model_id": M2}), PRICES)
    assert snap.cost_usd == Decimal("0")
    assert snap.details[0]["input_tokens"] == 0
