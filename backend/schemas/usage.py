"""Usage of an answer or a conversation, as a client may see it.

Built by ``backend.services.usage_view`` for one set of Show-usage boxes: each field group is
ABSENT (``None``) unless its box is on - the model names need Model, the token counts Tokens, the
cost fields Cost - and the whole object is absent for a user with no box on. Money is a decimal
string (``"0.01234567"``), never a float; the cost fields are ``null`` (never a value)
for a viewer who may see tokens only; the dollar sign and the rounding are the
clients' (``formatCostUsd`` in ``@collhive/chat-core``)."""

from __future__ import annotations

from pydantic import BaseModel


class UsageBoxesOut(BaseModel):
    """The three Show-usage boxes: what a user, a group or a viewer
    is shown of an answer's usage. Any combination is valid."""

    model: bool
    tokens: bool
    cost: bool


class UsageBoxesIn(BaseModel):
    """Body of a "set Show usage" call: all three boxes, replacing
    the previous setting."""

    model: bool
    tokens: bool
    cost: bool


class UsageOut(BaseModel):
    # The three token fields are absent unless the viewer has the Tokens box.
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    # Some call's usage was omitted by its provider (unmeasured).
    tokens_partial: bool = False
    # Absent unless the viewer may see cost. None: no cost is known (a row from
    # before the cost snapshot existed); with `cost_partial` it reads as "≈ ?".
    cost_usd: str | None = None
    # True when the cost leaves something out: an unpriced model, unmeasured
    # usage, or a row from before the snapshot.
    cost_partial: bool | None = None
    # The distinct model names of the turn's calls, in call order. Empty unless the
    # viewer has the Model box (a display setting: names also reach users through the
    # trace's `llm_step_models` rows).
    models: list[str] = []


class ConversationUsageModelOut(BaseModel):
    """One model's share of a conversation's usage."""

    # None: calls of answers from before the cost snapshot, which recorded no model.
    model_id: str | None = None
    model: str | None = None
    calls: int
    # Token fields: absent unless the viewer has the Tokens box.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: str | None = None
    cost_partial: bool | None = None


class ConversationUsageOut(BaseModel):
    """``GET /api/conversations/{id}/usage``: the conversation's total and its
    breakdown by model. Shown to a viewer with the Tokens or Cost box; each
    field follows its own box, as in the per-answer usage."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    tokens_partial: bool = False
    cost_usd: str | None = None
    cost_partial: bool | None = None
    models: list[ConversationUsageModelOut] = []
