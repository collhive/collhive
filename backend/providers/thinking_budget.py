"""A model's optional thinking budget in tokens.

``llm_models.thinking_budget_tokens`` caps the reasoning a model may spend, in
the form the provider takes. Only providers and models that accept a NUMBER
support it; every other one takes the thinking level only. This module is the
ONE place that rule lives: the model build (``registry._build_model``), the
save-time 422 and the ``thinking_budget_supported`` flag the admin form reads
all call it.

The mappings (pydantic-ai 2.63):

* Gemini (``google``): ``google_thinking_config={'include_thoughts': True,
  'thinking_budget': N}`` — ``GoogleModelSettings.google_thinking_config``
  (``models/google.py``), which ``GoogleModel._translate_thinking`` returns in
  place of the unified level. ``include_thoughts`` matches what the unified
  level sends today.
* OpenRouter: ``openrouter_reasoning={'enabled': True, 'max_tokens': N}`` —
  ``OpenRouterReasoning.max_tokens`` (``models/openrouter.py``), sent as the
  request's ``reasoning`` object and replacing the unified level.
* Anthropic, models that are not adaptive-thinking: ``anthropic_thinking=
  {'type': 'enabled', 'budget_tokens': N}`` (``models/anthropic/__init__.py``).
  An adaptive model has no budget; one whose profile sets
  ``anthropic_disallows_budget_thinking`` (Opus 4.7+, Haiku 5.5) answers 400.
"""

from __future__ import annotations

from typing import Any

from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.profiles.anthropic import ANTHROPIC_THINKING_BUDGET_MAP, anthropic_model_profile

from backend.db.constants import ProviderKind, ThinkingBudgetSupport


def thinking_budget_kind_support(kind: str) -> ThinkingBudgetSupport:
    """Whether a provider KIND takes a thinking budget: every model, some
    (Anthropic: not the adaptive-thinking ones), or none."""
    if kind in (ProviderKind.GOOGLE.value, ProviderKind.OPENROUTER.value):
        return ThinkingBudgetSupport.ALWAYS
    if kind == ProviderKind.ANTHROPIC.value:
        return ThinkingBudgetSupport.PER_MODEL
    return ThinkingBudgetSupport.NEVER


def thinking_budget_unsupported_reason(kind: str, model_identifier: str) -> str | None:
    """Why a model takes no thinking budget (a sentence for the admin), or
    ``None`` when it does."""
    support = thinking_budget_kind_support(kind)
    if support is ThinkingBudgetSupport.NEVER:
        return "This provider takes a thinking level only."
    if support is ThinkingBudgetSupport.PER_MODEL:
        profile = anthropic_model_profile(model_identifier) or {}
        # The second clause is defensive: in pydantic-ai 2.63 every model that
        # disallows a budget is also adaptive, but the two are separate flags.
        if profile.get("anthropic_supports_adaptive_thinking", False) or profile.get(
            "anthropic_disallows_budget_thinking", False
        ):
            return "This model thinks adaptively, so it takes a thinking level only."
    return None


def thinking_budget_support(kind: str, model_identifier: str) -> bool:
    """Whether a model takes a thinking budget in tokens."""
    return thinking_budget_unsupported_reason(kind, model_identifier) is None


def thinking_budget_settings(
    kind: str, model_identifier: str, budget_tokens: int
) -> dict[str, Any] | None:
    """The ``model_settings`` entries that send *budget_tokens* in the
    provider's own form (in place of the unified ``thinking`` level), or
    ``None`` when the model takes no budget."""
    if not thinking_budget_support(kind, model_identifier):
        return None
    if kind == ProviderKind.GOOGLE.value:
        return {
            "google_thinking_config": {"include_thoughts": True, "thinking_budget": budget_tokens}
        }
    if kind == ProviderKind.OPENROUTER.value:
        return {"openrouter_reasoning": {"enabled": True, "max_tokens": budget_tokens}}
    return {"anthropic_thinking": {"type": "enabled", "budget_tokens": budget_tokens}}


def _unwrapped(model: Any) -> Any:
    """The pydantic-ai model under any ``WrapperModel`` layers (TrackedModel)."""
    while isinstance(model, Model) and hasattr(model, "wrapped"):
        model = model.wrapped
    return model


def thinking_off_overrides(*models: Any) -> dict[str, Any]:
    """Settings that cancel a thinking budget's provider key for a call that
    must not think (the chat-policy guard sends ``thinking: False``), over
    every model the call may run on: the primary AND its backups re-run the
    same agent, and the keys are provider-prefixed, so an adapter ignores the
    ones that are not its own.

    The provider-specific keys win over the unified ``thinking`` in every
    adapter, whichever settings layer they come from, so a budgeted model
    would think regardless. Their "off" forms, pydantic-ai 2.63:

    * ``anthropic_thinking: {}`` — falsy, so ``_translate_thinking`` falls
      through to unified ``thinking=False`` (``models/anthropic/__init__.py``
      L1415-1416) and ``_settings_overriding_thinking`` does not list it (L1299).
    * ``google_thinking_config: {}`` — falsy, so ``_translate_thinking`` falls
      through (``models/google.py`` L1170) and it does not override (L1138).
    * ``openrouter_reasoning`` — exactly what pydantic-ai builds for unified
      ``thinking=False`` (``models/openrouter.py`` L743-748): ``{'effort':
      'none'}``, or ``{'effort': 'low'}`` when the model's profile has
      ``thinking_always_enabled`` (OpenRouter rejects ``none`` there: "Reasoning
      is mandatory"). A plain ``{'enabled': False}`` could 400 on such a route.
      Across several OpenRouter models ``low`` wins over ``none``.

    Only the keys a model's own settings carry are returned, so a model with
    no budget adds nothing."""
    out: dict[str, Any] = {}
    for model in models:
        inner = _unwrapped(model)
        settings = getattr(inner, "settings", None) or {}
        if isinstance(inner, AnthropicModel) and "anthropic_thinking" in settings:
            out["anthropic_thinking"] = {}
        if isinstance(inner, GoogleModel) and "google_thinking_config" in settings:
            out["google_thinking_config"] = {}
        if isinstance(inner, OpenRouterModel) and "openrouter_reasoning" in settings:
            mandatory = inner.profile.get("thinking_always_enabled", False)
            if mandatory or "openrouter_reasoning" not in out:
                out["openrouter_reasoning"] = {"effort": "low" if mandatory else "none"}
    return out


def sent_thinking_budget(model: Any) -> int | None:
    """The thinking budget in tokens a built model sends on every call, or
    ``None`` when it sends none: an explicit ``thinking_budget_tokens`` (any
    supported provider), else an Anthropic non-adaptive model's level mapped
    through ``ANTHROPIC_THINKING_BUDGET_MAP``. One source for "does this model
    send a budget, and how big" (the title and summary calls drop their own
    ``max_tokens`` when it does)."""
    inner = _unwrapped(model)
    settings = getattr(inner, "settings", None) or {}
    anthropic = settings.get("anthropic_thinking")
    if isinstance(anthropic, dict) and anthropic.get("type") == "enabled":
        return anthropic.get("budget_tokens")
    google = settings.get("google_thinking_config")
    if isinstance(google, dict) and google.get("thinking_budget"):
        return google["thinking_budget"]
    reasoning = settings.get("openrouter_reasoning")
    if isinstance(reasoning, dict) and reasoning.get("max_tokens"):
        return reasoning["max_tokens"]
    level = settings.get("thinking")
    if isinstance(level, str) and isinstance(inner, AnthropicModel):
        profile = inner.profile
        if not (
            profile.get("anthropic_supports_adaptive_thinking", False)
            or profile.get("anthropic_disallows_budget_thinking", False)
        ):
            return ANTHROPIC_THINKING_BUDGET_MAP.get(level)  # type: ignore[arg-type]
    return None
