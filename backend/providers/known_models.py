"""The known-models table: limits and costs for models whose
provider's model list reports none of them (OpenAI's ``/v1/models`` lists ids
only). It extends ``canonical_models.py`` (context window and costs) with the
output cap, and is only a fallback — what a provider reports always wins.

Matched by kind and exact model id, or a dated snapshot of one (``gpt-4o-2024-08-06``
is ``gpt-4o``). Never by prefix: ``gpt-4o-audio-preview`` and ``o3-pro`` are
different models with different limits and prices, so they stay empty.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from backend.db.constants import ProviderKind
from backend.providers.canonical_models import CANONICAL_MODELS


@dataclass(frozen=True)
class KnownLimits:
    context_window: int | None = None
    max_output_tokens: int | None = None
    cost_per_1k_input_tokens: Decimal | None = None
    cost_per_1k_output_tokens: Decimal | None = None


# Maximum output tokens per model, by kind and exact id (the vendors'
# published model pages). Models absent here have no known cap.
_MAX_OUTPUT_TOKENS: dict[ProviderKind, dict[str, int]] = {
    ProviderKind.OPENAI: {
        "gpt-4o": 16384,
        "gpt-4o-mini": 16384,
        "o3": 100000,
        "o3-mini": 100000,
        "o4-mini": 100000,
    },
    ProviderKind.ANTHROPIC: {
        "claude-sonnet-4-6": 64000,
        "claude-haiku-4-5-20251001": 64000,
        "claude-3-5-sonnet-20241022": 8192,
        "claude-3-5-haiku-20241022": 8192,
    },
}

_SNAPSHOT_SUFFIX = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")


def _table() -> dict[ProviderKind, dict[str, KnownLimits]]:
    out: dict[ProviderKind, dict[str, KnownLimits]] = {}
    for kind, models in CANONICAL_MODELS.items():
        rows = out.setdefault(kind, {})
        for m in models:
            rows[m.model_identifier] = KnownLimits(
                context_window=m.context_window,
                max_output_tokens=_MAX_OUTPUT_TOKENS.get(kind, {}).get(m.model_identifier),
                cost_per_1k_input_tokens=m.cost_per_1k_input_tokens,
                cost_per_1k_output_tokens=m.cost_per_1k_output_tokens,
            )
    return out


_KNOWN: dict[ProviderKind, dict[str, KnownLimits]] = _table()


def known_limits(kind: ProviderKind, model_identifier: str) -> KnownLimits | None:
    rows = _KNOWN.get(kind)
    if not rows:
        return None
    hit = rows.get(model_identifier)
    if hit is not None:
        return hit
    base = _SNAPSHOT_SUFFIX.sub("", model_identifier)
    return rows.get(base) if base != model_identifier else None
