"""What a client may be sent of a turn's usage.

The one place the visibility rule is applied, server-side, before a frame or a
read leaves: a user sees the model names, the tokens and the estimated cost iff
they hold the DEBUG grant (all three), else the three boxes an admin set on
their account and their groups (``users.usage_show_*``, ``groups.usage_show_*``,
per box the most permissive), each box gating its own fields independently.
There is no workspace setting and no security-profile override.
``usage_from_row`` turns a stored audit row's columns into the wire shape
(``backend.schemas.usage.UsageOut``) for one set of boxes: ``None`` when none is
on, and a field whose box is off is absent (``None``) everywhere in it.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from backend.services.actor import Actor
from backend.services.usage_boxes import ALL_USAGE, NO_USAGE, UsageBoxes
from backend.services.usage_cost import PARTIAL_UNMEASURED, UsageCost, counted_calls


def effective_visibility(debug_enabled: bool, setting: UsageBoxes | None) -> UsageBoxes:
    """What a user may see of usage: DEBUG always all three, else *setting*."""
    if debug_enabled:
        return ALL_USAGE
    return setting if setting is not None else NO_USAGE


def visibility_of(actor: Actor) -> UsageBoxes:
    """What *actor* may see of usage (see ``effective_visibility``)."""
    return effective_visibility(actor.debug_enabled, actor.usage)


def _money(value: Any) -> str | None:
    if value is None:
        return None
    return format(Decimal(str(value)), "f")


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def usage_from_row(
    token_usage: Mapping[str, Any] | None,
    *,
    cost_usd: Any,
    cost_partial: bool | None,
    cost_details: list[dict[str, Any]] | None,
    visibility: UsageBoxes,
) -> dict[str, Any] | None:
    """The wire shape of one audit row's usage for *visibility*, or ``None``
    when there is nothing to show (no usage, or the viewer may see none). A
    field whose box is off is not in the result (``None``): model names need
    Model, token counts Tokens, cost Cost - each decided on its own.

    A row from before the cost snapshot (``cost_details`` NULL) shows its
    tokens (from ``token_usage``) and an unknown, partial cost."""
    if not visibility.any:
        return None
    with_cost, with_tokens, with_model = visibility.cost, visibility.tokens, visibility.model
    has_snapshot = isinstance(cost_details, list) and bool(cost_details)
    if has_snapshot:
        source = [c for c in cost_details if isinstance(c, Mapping)]  # type: ignore[union-attr]
    else:
        source = [
            {
                "model": c.get("model"),
                "input_tokens": c.get("input_tokens"),
                "output_tokens": c.get("output_tokens"),
                "partial_reason": PARTIAL_UNMEASURED
                if _int(c.get("unmeasured_requests"))
                else None,
            }
            for c in counted_calls(token_usage)
        ]
    if not source:
        return None

    models: list[str] = []
    tokens_in = tokens_out = 0
    tokens_partial = False
    for c in source:
        tokens_in += _int(c.get("input_tokens"))
        tokens_out += _int(c.get("output_tokens"))
        reason = c.get("partial_reason")
        tokens_partial = tokens_partial or (
            reason == PARTIAL_UNMEASURED or bool(_int(c.get("unmeasured_requests")))
        )
        name = c.get("model")
        if with_model and name and name not in models:
            models.append(name)

    # Only what the clients read: the distinct model names (the per-answer line, Model box),
    # the token totals (Tokens) and the cost (Cost). Per-call detail is not sent.
    out: dict[str, Any] = {
        "input_tokens": tokens_in if with_tokens else None,
        "output_tokens": tokens_out if with_tokens else None,
        "total_tokens": tokens_in + tokens_out if with_tokens else None,
        "tokens_partial": tokens_partial if with_tokens else False,
        "models": models,
    }
    if with_cost:
        out["cost_usd"] = _money(cost_usd) if has_snapshot else None
        out["cost_partial"] = bool(cost_partial) if has_snapshot else True
    return out


def usage_from_snapshot(
    token_usage: Mapping[str, Any] | None, snapshot: UsageCost | None, visibility: UsageBoxes
) -> dict[str, Any] | None:
    """The wire shape of a turn that has just ended (its ``response`` frame),
    from the snapshot the audit row is about to store."""
    return usage_from_row(
        token_usage,
        cost_usd=snapshot.cost_usd if snapshot is not None else None,
        cost_partial=snapshot.partial if snapshot is not None else None,
        cost_details=snapshot.details if snapshot is not None else None,
        visibility=visibility,
    )


def merge_usage(base: dict[str, Any] | None, extra: dict[str, Any] | None) -> dict[str, Any] | None:
    """Add a Continue's usage (*extra*) to the answer's so far (*base*), both in
    the wire shape of ``usage_from_row``: tokens and cost summed,
    partial flags ORed, *extra*'s model names appended when new. Chained Continues accumulate by
    merging one after another. Cost keys appear only when a side carries them -
    a viewer without the Cost box never gets one - and a side whose cost is
    unknown (a row from before the snapshot) makes the sum partial."""
    if extra is None:
        return base
    if base is None:
        return dict(extra)

    def total(key: str) -> int | None:
        both = [d[key] for d in (base, extra) if d.get(key) is not None]
        return sum(both) if both else None

    merged: dict[str, Any] = {
        "input_tokens": total("input_tokens"),
        "output_tokens": total("output_tokens"),
        "total_tokens": total("total_tokens"),
        "tokens_partial": bool(base.get("tokens_partial") or extra.get("tokens_partial")),
        "models": [
            *base.get("models", []),
            *(m for m in extra.get("models", []) if m not in base.get("models", [])),
        ],
    }
    if "cost_usd" in base or "cost_usd" in extra:
        costs = [
            Decimal(str(d["cost_usd"])) for d in (base, extra) if d.get("cost_usd") is not None
        ]
        unknown = any(d.get("cost_usd") is None for d in (base, extra))
        merged["cost_usd"] = format(sum(costs, Decimal(0)), "f") if costs else None
        merged["cost_partial"] = bool(
            unknown or base.get("cost_partial") or extra.get("cost_partial")
        )
    return merged
