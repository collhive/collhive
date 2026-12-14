"""What a client may be sent of a stored usage, for each
combination of the user's three Show-usage boxes and the DEBUG grant. The server
applies the rule once, here; the client never receives what it must not show."""

from __future__ import annotations

from decimal import Decimal

import pytest

from backend.services.actor import Actor
from backend.services.usage_boxes import ALL_USAGE, NO_USAGE, UsageBoxes
from backend.services.usage_view import usage_from_row, visibility_of

M1 = "11111111-1111-1111-1111-111111111111"


NONE = NO_USAGE
MODEL = UsageBoxes(model=True)
TOKENS = UsageBoxes(tokens=True)
COST = UsageBoxes(cost=True)
TOKENS_AND_COST = UsageBoxes(tokens=True, cost=True)


def _actor(visibility=NO_USAGE, debug=False) -> Actor:
    import uuid

    return Actor(
        id=uuid.uuid4(),
        email="a@b.c",
        display_name="A",
        role="user",
        debug_enabled=debug,
        usage=visibility,
    )


def _calls():
    return [
        {
            "agent_purpose": "route",
            "model_id": M1,
            "model": "M",
            "role": "primary",
            "input_tokens": 1000,
            "output_tokens": 100,
            "requests": 1,
        },
        {
            "agent_purpose": "tool_loop",
            "model_id": M1,
            "model": "M",
            "role": "backup",
            "backup_position": 1,
            "input_tokens": 1500,
            "output_tokens": 400,
            "requests": 1,
            "unmeasured_requests": 1,
        },
    ]


def _details():
    return [
        {
            "purpose": "route",
            "model_id": M1,
            "model": "M",
            "role": "primary",
            "input_tokens": 1000,
            "output_tokens": 100,
            "cost": "0.00450000",
            "partial_reason": None,
        },
        {
            "purpose": "tool_loop",
            "model_id": M1,
            "model": "M",
            "role": "backup",
            "backup_position": 1,
            "input_tokens": 1500,
            "output_tokens": 400,
            "cost": "0.01050000",
            "partial_reason": "unmeasured",
            "unmeasured_requests": 1,
        },
    ]


TOKEN_USAGE = {"input_tokens": 2500, "output_tokens": 500, "requests": 2, "calls": _calls()}


def _row(visibility):
    return usage_from_row(
        TOKEN_USAGE,
        cost_usd=Decimal("0.01500000"),
        cost_partial=True,
        cost_details=_details(),
        visibility=visibility,
    )


@pytest.mark.parametrize(
    ("setting", "debug", "expected"),
    [
        (NONE, False, NONE),
        (TOKENS, False, TOKENS),
        (TOKENS_AND_COST, False, TOKENS_AND_COST),
        (COST, False, COST),
        (NONE, True, ALL_USAGE),
        (TOKENS, True, ALL_USAGE),
    ],
)
def test_debug_always_sees_all_three(setting, debug, expected):
    assert visibility_of(_actor(setting, debug)) == expected


def test_no_box_sends_nothing_at_all():
    assert _row(NONE) is None


def test_tokens_only_carries_no_cost_and_no_model_anywhere():
    out = _row(TOKENS)
    assert out["input_tokens"] == 2500
    assert out["output_tokens"] == 500
    assert out["total_tokens"] == 3000
    assert "cost_usd" not in out
    assert "cost_partial" not in out
    assert out["models"] == []
    # unmeasured usage is about the tokens, so it is still said
    assert out["tokens_partial"] is True
    assert "cost" not in str(out).lower().replace("cost_usd", "")  # no cost leaks by any key
    assert "'M'" not in str(out)  # nor the model


def test_cost_alone_carries_no_token_counts():
    out = _row(COST)
    assert out["cost_usd"] == "0.01500000"
    assert out["input_tokens"] is None
    assert out["output_tokens"] is None
    assert out["total_tokens"] is None
    assert out["tokens_partial"] is False
    assert out["models"] == []


def test_model_alone_carries_only_the_model_names():
    out = _row(MODEL)
    assert out["models"] == ["M"]
    assert out["total_tokens"] is None
    assert "cost_usd" not in out
    assert out["tokens_partial"] is False


def test_the_model_box_alone_gates_the_names_and_no_per_call_detail_is_sent():
    """Mutation-proof: drop the Model gate and the names reach a viewer without the box."""
    for boxes in (TOKENS, COST, TOKENS_AND_COST):
        assert _row(boxes)["models"] == []
    shown = _row(UsageBoxes(model=True, tokens=True, cost=True))
    assert shown["models"] == ["M"]
    # Nothing per call (purpose, role, kind, per-call tokens or cost) is sent to anyone.
    assert "calls" not in shown


def test_models_are_distinct_and_in_call_order():
    details = [
        {
            "purpose": "route",
            "model": "B",
            "role": "primary",
            "input_tokens": 1,
            "output_tokens": 1,
        },
        {
            "purpose": "tool_loop",
            "model": "A",
            "role": "primary",
            "input_tokens": 1,
            "output_tokens": 1,
        },
        {
            "purpose": "policy_guard",
            "model": "B",
            "role": "primary",
            "input_tokens": 1,
            "output_tokens": 1,
        },
        {
            "purpose": "tool_loop",
            "model": None,
            "role": "backup",
            "input_tokens": 1,
            "output_tokens": 1,
        },
    ]
    out = usage_from_row(
        TOKEN_USAGE,
        cost_usd=Decimal("0"),
        cost_partial=False,
        cost_details=details,
        visibility=MODEL,
    )
    assert out["models"] == ["B", "A"]


def test_tokens_and_cost_carries_the_snapshot():
    out = _row(UsageBoxes(model=True, tokens=True, cost=True))
    assert out["cost_usd"] == "0.01500000"
    assert out["cost_partial"] is True
    assert out["models"] == ["M"]


def test_a_row_from_before_the_migration_shows_tokens_and_a_partial_cost():
    out = usage_from_row(
        {
            "input_tokens": 10,
            "output_tokens": 5,
            "calls": [{"agent_purpose": "tool_loop", "input_tokens": 10, "output_tokens": 5}],
        },
        cost_usd=None,
        cost_partial=None,
        cost_details=None,
        visibility=UsageBoxes(model=True, tokens=True, cost=True),
    )
    assert out["total_tokens"] == 15
    assert out["cost_usd"] is None
    assert out["cost_partial"] is True
    assert out["models"] == []


def test_the_title_call_is_not_counted():
    usage = {
        "calls": [
            {"agent_purpose": "title_generation", "input_tokens": 999, "output_tokens": 999},
            {"agent_purpose": "tool_loop", "input_tokens": 1, "output_tokens": 2},
        ]
    }
    out = usage_from_row(
        usage,
        cost_usd=None,
        cost_partial=None,
        cost_details=None,
        visibility=TOKENS,
    )
    assert out["total_tokens"] == 3


def test_no_usage_is_none_for_every_box_combination():
    for v in (MODEL, TOKENS, COST, ALL_USAGE):
        assert (
            usage_from_row(None, cost_usd=None, cost_partial=None, cost_details=None, visibility=v)
            is None
        )
        assert (
            usage_from_row(
                {"calls": []}, cost_usd=None, cost_partial=None, cost_details=None, visibility=v
            )
            is None
        )


def test_merge_usage_sums_tokens_and_cost_ors_partial_and_unions_models() -> None:
    from backend.services.usage_view import merge_usage

    base = usage_from_row(
        TOKEN_USAGE,
        cost_usd=Decimal("0.01500000"),
        cost_partial=False,
        cost_details=[{**d, "partial_reason": None} for d in _details()],
        visibility=UsageBoxes(model=True, tokens=True, cost=True),
    )
    extra = usage_from_row(
        {"calls": [{"agent_purpose": "tool_loop", "input_tokens": 10, "output_tokens": 5}]},
        cost_usd=Decimal("0.00200000"),
        cost_partial=True,
        cost_details=[
            {
                "purpose": "tool_loop",
                "model": "M",
                "role": "primary",
                "input_tokens": 10,
                "output_tokens": 5,
                "cost": "0.00200000",
                "partial_reason": "unpriced",
            }
        ],
        visibility=UsageBoxes(model=True, tokens=True, cost=True),
    )
    merged = merge_usage(base, extra)
    assert merged["input_tokens"] == 2510
    assert merged["output_tokens"] == 505
    assert merged["total_tokens"] == 3015
    assert merged["cost_usd"] == "0.01700000"
    assert merged["cost_partial"] is True
    assert merged["models"] == ["M"]
    # the inputs are not mutated
    assert base["models"] == ["M"] and extra["models"] == ["M"]


def test_merge_usage_handles_missing_sides() -> None:
    from backend.services.usage_view import merge_usage

    extra = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "tokens_partial": True,
        "models": ["X"],
    }
    assert merge_usage(None, None) is None
    only_extra = merge_usage(None, extra)
    assert only_extra["models"] == ["X"]
    base = {
        "input_tokens": 1,
        "output_tokens": 1,
        "total_tokens": 2,
        "tokens_partial": False,
        "models": ["Y"],
    }
    assert merge_usage(base, None) == base
    merged = merge_usage(base, extra)
    assert merged["tokens_partial"] is True
    assert merged["models"] == ["Y", "X"]
    # tokens-only: no cost key appears
    assert "cost_usd" not in merged


def test_merge_usage_of_an_old_row_stays_partial_and_costless() -> None:
    from backend.services.usage_view import merge_usage

    old = usage_from_row(
        {"calls": [{"agent_purpose": "tool_loop", "input_tokens": 1, "output_tokens": 1}]},
        cost_usd=None,
        cost_partial=None,
        cost_details=None,
        visibility=UsageBoxes(model=True, tokens=True, cost=True),
    )
    new = usage_from_row(
        {"calls": [{"agent_purpose": "tool_loop", "input_tokens": 2, "output_tokens": 2}]},
        cost_usd=Decimal("0.5"),
        cost_partial=False,
        cost_details=[
            {
                "purpose": "tool_loop",
                "input_tokens": 2,
                "output_tokens": 2,
                "cost": "0.5",
                "partial_reason": None,
            }
        ],
        visibility=UsageBoxes(model=True, tokens=True, cost=True),
    )
    merged = merge_usage(old, new)
    assert merged["cost_partial"] is True
    assert merged["cost_usd"] == "0.5"


def test_merge_usage_keeps_absent_token_fields_absent() -> None:
    from backend.services.usage_view import merge_usage

    a = _row(COST)
    b = _row(COST)
    merged = merge_usage(a, b)
    assert merged["input_tokens"] is None and merged["total_tokens"] is None
    assert merged["cost_usd"] == "0.03000000"
