"""A model's optional thinking budget in tokens: which provider
kinds and models take a number, and the exact ``model_settings`` each one is
built with. No budget means byte-identical settings to before."""

from __future__ import annotations

import pytest

from backend.db.constants import ProviderKind
from backend.providers.registry import _build_model
from backend.providers.thinking_budget import thinking_budget_support

_URL = "http://example.invalid/v1"
# Budgeted thinking (not adaptive), adaptive thinking, and adaptive thinking
# that refuses a budget outright.
_ANTHROPIC_BUDGETED = "claude-sonnet-4-5"
_ANTHROPIC_ADAPTIVE = "claude-sonnet-5"
_ANTHROPIC_NO_BUDGET = "claude-opus-4-7"

_NUMERIC = {ProviderKind.GOOGLE, ProviderKind.OPENROUTER}


def _settings(kind: ProviderKind, identifier: str = "m", **kw):
    if kind == ProviderKind.OPENROUTER and "/" not in identifier:
        identifier = "anthropic/claude-sonnet-4.5"
    return _build_model(identifier, kind, _URL, "k", **kw).settings


@pytest.mark.parametrize("kind", [k for k in ProviderKind if k != ProviderKind.ANTHROPIC])
def test_support_is_google_and_openrouter_only_among_the_non_anthropic_kinds(kind):
    assert thinking_budget_support(kind.value, "m") is (kind in _NUMERIC)


@pytest.mark.parametrize(
    ("identifier", "supported"),
    [
        (_ANTHROPIC_BUDGETED, True),
        (_ANTHROPIC_ADAPTIVE, False),
        (_ANTHROPIC_NO_BUDGET, False),
    ],
)
def test_anthropic_supports_a_budget_only_when_the_model_is_not_adaptive(identifier, supported):
    assert thinking_budget_support("anthropic", identifier) is supported


def test_gemini_gets_thinking_budget_and_no_level():
    assert _settings(ProviderKind.GOOGLE, "gemini-2.5-flash", thinking_budget_tokens=4096) == {
        "google_thinking_config": {"include_thoughts": True, "thinking_budget": 4096}
    }
    # The level is dropped when a budget is set.
    assert _settings(
        ProviderKind.GOOGLE, "gemini-2.5-flash", thinking_level="high", thinking_budget_tokens=4096
    ) == {"google_thinking_config": {"include_thoughts": True, "thinking_budget": 4096}}


def test_openrouter_gets_reasoning_max_tokens_and_no_level():
    expected = {"openrouter_reasoning": {"enabled": True, "max_tokens": 3000}}
    assert _settings(ProviderKind.OPENROUTER, thinking_budget_tokens=3000) == expected
    assert (
        _settings(ProviderKind.OPENROUTER, thinking_level="low", thinking_budget_tokens=3000)
        == expected
    )


def test_a_budgeted_anthropic_model_gets_budget_tokens_and_no_level():
    expected = {"anthropic_thinking": {"type": "enabled", "budget_tokens": 5000}}
    assert (
        _settings(ProviderKind.ANTHROPIC, _ANTHROPIC_BUDGETED, thinking_budget_tokens=5000)
        == expected
    )
    assert (
        _settings(
            ProviderKind.ANTHROPIC,
            _ANTHROPIC_BUDGETED,
            thinking_level="high",
            thinking_budget_tokens=5000,
        )
        == expected
    )


def test_the_budget_sits_beside_the_output_cap():
    assert _settings(
        ProviderKind.GOOGLE,
        "gemini-2.5-flash",
        thinking_budget_tokens=1000,
        max_output_tokens=2000,
    ) == {
        "google_thinking_config": {"include_thoughts": True, "thinking_budget": 1000},
        "max_tokens": 2000,
    }


@pytest.mark.parametrize(
    ("kind", "identifier"),
    [
        (ProviderKind.ANTHROPIC, _ANTHROPIC_ADAPTIVE),
        (ProviderKind.OPENAI, "gpt-5"),
        (ProviderKind.VLLM, "m"),
        (ProviderKind.OLLAMA, "m"),
    ],
)
def test_an_unsupported_model_ignores_a_stored_budget_and_keeps_its_level(kind, identifier):
    # Never reached through the API (it refuses the save); a stored value on a
    # model whose profile later changed must not break the call.
    assert _settings(kind, identifier, thinking_level="low", thinking_budget_tokens=4096) == {
        "thinking": "low"
    }


@pytest.mark.parametrize(
    ("kind", "identifier"),
    [
        (ProviderKind.GOOGLE, "gemini-2.5-flash"),
        (ProviderKind.OPENROUTER, "anthropic/claude-sonnet-4.5"),
        (ProviderKind.ANTHROPIC, _ANTHROPIC_BUDGETED),
    ],
)
def test_without_a_budget_the_settings_are_what_they_were(kind, identifier):
    assert _settings(kind, identifier) is None
    assert _settings(kind, identifier, thinking_level="medium") == {"thinking": "medium"}
    assert _settings(kind, identifier, thinking_level="off") == {"thinking": False}
