"""Shape parsers for provider model-list responses.

Tried in order: Anthropic → OpenAI → Google.
Anthropic is tried before OpenAI because both share a `data[].id` structure;
the Anthropic discriminator (`display_name` on each item) is checked first to
preserve the richer display name.
"""

from decimal import Decimal, InvalidOperation
from typing import Any

from backend.llm_discovery.schemas import DiscoveredModel


def _tokens(value: Any) -> int | None:
    """A reported token limit: a positive integer, else unreported (a string,
    a boolean, zero or a negative number is not a limit)."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _per_1k(per_token_usd: Any) -> Decimal | None:
    """OpenRouter prices are USD per token as strings; ``llm_models`` stores
    USD per 1k tokens. Negative (OpenRouter uses -1 for "varies") or
    unparseable means unreported."""
    if isinstance(per_token_usd, bool) or not isinstance(per_token_usd, (str, int, float)):
        return None
    try:
        value = Decimal(str(per_token_usd))
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    per_1k = (value * 1000).normalize()
    return per_1k.quantize(Decimal(1)) if per_1k.as_tuple().exponent > 0 else per_1k  # type: ignore[operator]


def _parse_anthropic_shape(raw: Any) -> list[DiscoveredModel] | None:
    """Match: root has `data` list and items carry `display_name`."""
    if not isinstance(raw, dict):
        return None
    data = raw.get("data")
    if not isinstance(data, list) or not data:
        return None
    # Require at least one item to have display_name (Anthropic discriminator)
    if not any(isinstance(item, dict) and "display_name" in item for item in data):
        return None
    result = []
    for item in data:
        if not isinstance(item, dict) or "id" not in item:
            continue
        result.append(
            DiscoveredModel(
                id=item["id"],
                display_name=item.get("display_name") or None,
                # Anthropic's Models API (since Mar 2026): the context window
                # and the output cap.
                context_window=_tokens(item.get("max_input_tokens")),
                max_output_tokens=_tokens(item.get("max_tokens")),
            )
        )
    return result or None


def _parse_openai_shape(raw: Any) -> list[DiscoveredModel] | None:
    """Match: root has `data` list and items carry `id` (OpenAI de-facto standard)."""
    if not isinstance(raw, dict):
        return None
    data = raw.get("data")
    if not isinstance(data, list) or not data:
        return None
    if not any(isinstance(item, dict) and "id" in item for item in data):
        return None
    result = []
    for item in data:
        if not isinstance(item, dict) or "id" not in item:
            continue
        top = item.get("top_provider")
        pricing = item.get("pricing")
        pricing = pricing if isinstance(pricing, dict) else {}
        result.append(
            DiscoveredModel(
                id=item["id"],
                display_name=None,
                # OpenRouter: context_length / top_provider.max_completion_tokens /
                # pricing; vLLM: max_model_len. Plain OpenAI reports none.
                context_window=_tokens(item.get("context_length"))
                or _tokens(item.get("max_model_len")),
                max_output_tokens=_tokens(top.get("max_completion_tokens"))
                if isinstance(top, dict)
                else None,
                cost_per_1k_input_tokens=_per_1k(pricing.get("prompt")),
                cost_per_1k_output_tokens=_per_1k(pricing.get("completion")),
            )
        )
    return result or None


def _parse_google_shape(raw: Any) -> list[DiscoveredModel] | None:
    """Match: root has `models` list and items carry `name` (Google Gemini)."""
    if not isinstance(raw, dict):
        return None
    models = raw.get("models")
    if not isinstance(models, list) or not models:
        return None
    if not any(isinstance(item, dict) and "name" in item for item in models):
        return None
    result = []
    for item in models:
        if not isinstance(item, dict) or "name" not in item:
            continue
        raw_name: str = item["name"]
        # Strip "models/" prefix used by Gemini
        model_id = raw_name.removeprefix("models/")
        display = item.get("displayName") or None
        result.append(
            DiscoveredModel(
                id=model_id,
                display_name=display,
                context_window=_tokens(item.get("inputTokenLimit")),
                max_output_tokens=_tokens(item.get("outputTokenLimit")),
            )
        )
    return result or None


def parse_models_response(raw: Any) -> list[DiscoveredModel] | None:
    """Try known response shapes in order. Returns parsed list or None if none match."""
    for parser in (_parse_anthropic_shape, _parse_openai_shape, _parse_google_shape):
        try:
            result = parser(raw)
            if result is not None:
                return result
        except Exception:
            continue
    return None
