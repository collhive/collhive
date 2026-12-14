"""The estimated cost of a turn.

A turn's ``audit_tool_calls.token_usage.calls[]`` lists every model call it
made (routing, the persona's run, the guard, a regeneration, each backup
attempt) with its tokens and the model that made it. ``compute_usage_cost``
prices each call at the model's ``cost_per_1k_input_tokens`` /
``cost_per_1k_output_tokens`` AT THAT MOMENT and returns the snapshot the
audit row stores in the same INSERT (``cost_usd``, ``cost_partial``,
``cost_details``) - the table is append-only, so a later price change never
rewrites an old answer.

An estimate, hence the "≈" in the clients: cached and thinking tokens are
priced at the plain input and output rates. A call is *partial* when its
model has no price (or only half of one, or is unknown) or when the provider
omitted usage for some of its requests (pydantic-ai's ``unmeasured_requests``,
2.59+): its tokens still count, its cost is only what could be priced.

What a client may be sent of a stored row (the visibility rule) is
``backend.services.usage_view``; this module only computes and prices.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import (
    USAGE_COST_DECIMALS,
    USAGE_EXCLUDED_AGENT_PURPOSES,
    USAGE_TOKENS_PER_PRICE_UNIT,
)
from backend.db.models.providers import LlmModel

_QUANTUM = Decimal(1).scaleb(-USAGE_COST_DECIMALS)

PARTIAL_UNPRICED = "unpriced"
PARTIAL_UNMEASURED = "unmeasured"


@dataclass(frozen=True)
class ModelPrice:
    """A model's prices, USD per 1000 tokens (``None``: not set)."""

    input_per_1k: Decimal | None
    output_per_1k: Decimal | None


@dataclass(frozen=True)
class UsageCost:
    """What the audit row stores: the total of the priced parts, whether it is
    partial, and one entry per counted call."""

    cost_usd: Decimal
    partial: bool
    details: list[dict[str, Any]] = field(default_factory=list)


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(_QUANTUM, rounding=ROUND_HALF_UP)


def counted_calls(token_usage: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    """The calls of a stored ``token_usage`` that count towards the usage."""
    calls = token_usage.get("calls") if isinstance(token_usage, Mapping) else None
    if not isinstance(calls, list):
        return []
    return [
        c
        for c in calls
        if isinstance(c, Mapping) and c.get("agent_purpose") not in USAGE_EXCLUDED_AGENT_PURPOSES
    ]


def _price_call(
    tokens_in: int, tokens_out: int, price: ModelPrice | None
) -> tuple[Decimal | None, bool]:
    """``(cost, fully_priced)``: the cost of what could be priced (``None``
    when nothing could), and whether both rates were known."""
    if price is None or (price.input_per_1k is None and price.output_per_1k is None):
        return None, False
    cost = Decimal(0)
    if price.input_per_1k is not None:
        cost += tokens_in * price.input_per_1k / USAGE_TOKENS_PER_PRICE_UNIT
    if price.output_per_1k is not None:
        cost += tokens_out * price.output_per_1k / USAGE_TOKENS_PER_PRICE_UNIT
    return _quantize(cost), price.input_per_1k is not None and price.output_per_1k is not None


def compute_usage_cost(
    token_usage: Mapping[str, Any] | None, prices: Mapping[str, ModelPrice]
) -> UsageCost | None:
    """Price every counted call of *token_usage*; ``None`` when it has none.

    *prices* maps a model id (text) to its prices; a call whose ``model_id`` is
    missing from it (or absent) is unpriced."""
    calls = counted_calls(token_usage)
    if not calls:
        return None
    total = Decimal(0)
    partial = False
    details: list[dict[str, Any]] = []
    for call in calls:
        tokens_in = _int(call.get("input_tokens"))
        tokens_out = _int(call.get("output_tokens"))
        unmeasured = _int(call.get("unmeasured_requests"))
        model_id = call.get("model_id")
        cost, fully_priced = _price_call(
            tokens_in, tokens_out, prices.get(str(model_id)) if model_id else None
        )
        reason: str | None = None
        if not fully_priced:
            reason = PARTIAL_UNPRICED
        elif unmeasured:
            reason = PARTIAL_UNMEASURED
        if cost is not None:
            total += cost
        partial = partial or reason is not None
        detail: dict[str, Any] = {
            "purpose": call.get("agent_purpose"),
            "model_id": str(model_id) if model_id else None,
            "model": call.get("model"),
            "role": call.get("role") or "primary",
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "cost": format(cost, "f") if cost is not None else None,
            "partial_reason": reason,
        }
        if call.get("backup_position") is not None:
            detail["backup_position"] = call["backup_position"]
        if call.get("kind"):
            detail["kind"] = call["kind"]
        if unmeasured:
            detail["unmeasured_requests"] = unmeasured
        details.append(detail)
    return UsageCost(cost_usd=_quantize(total), partial=partial, details=details)


async def load_model_prices(db: AsyncSession, model_ids: Sequence[str]) -> dict[str, ModelPrice]:
    """The current prices of the given models (ids as text)."""
    ids: list[UUID] = []
    for raw in model_ids:
        try:
            ids.append(UUID(str(raw)))
        except (ValueError, AttributeError, TypeError):
            continue
    if not ids:
        return {}
    rows = await db.execute(
        select(
            LlmModel.id, LlmModel.cost_per_1k_input_tokens, LlmModel.cost_per_1k_output_tokens
        ).where(LlmModel.id.in_(ids))
    )
    return {
        str(model_id): ModelPrice(
            Decimal(cin) if cin is not None else None,
            Decimal(cout) if cout is not None else None,
        )
        for model_id, cin, cout in rows.all()
    }


def model_ids_of(token_usage: Mapping[str, Any] | None) -> list[str]:
    """The distinct model ids the counted calls ran on."""
    seen: dict[str, None] = {}
    for call in counted_calls(token_usage):
        if call.get("model_id"):
            seen[str(call["model_id"])] = None
    return list(seen)


async def snapshot_of(db: AsyncSession, token_usage: Mapping[str, Any] | None) -> UsageCost | None:
    """``compute_usage_cost`` with the prices read from the database now."""
    if not counted_calls(token_usage):
        return None
    return compute_usage_cost(token_usage, await load_model_prices(db, model_ids_of(token_usage)))
