"""A budget must not undercut the chat-policy
guard's ``thinking: False`` (the provider keys win over the unified setting),
and a call-level ``max_tokens`` must not undercut a thinking budget that is
sent (the title call and the summariser)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from anthropic.types.beta import BetaMessage, BetaToolUseBlock, BetaUsage
from pydantic_ai.models.function import FunctionModel

from backend.activity.tracked_model import TrackedModel
from backend.agents.chat_policy import EffectivePolicy, run_policy_guard
from backend.constants import TITLE_MAX_TOKENS
from backend.db.constants import ProviderKind
from backend.providers.registry import _build_model
from backend.providers.thinking_budget import (
    sent_thinking_budget,
    thinking_budget_support,
    thinking_off_overrides,
)
from backend.services._conversations_title_generator import title_model_settings
from backend.services.conversation_summary import RollingSummary

_URL = "http://example.invalid/v1"
SONNET45 = "claude-sonnet-4-5"  # Anthropic, budgeted (not adaptive)
SONNET5 = "claude-sonnet-5"  # Anthropic, adaptive
GEMINI = "gemini-2.5-flash"
OR = "anthropic/claude-sonnet-4.5"

POLICY = EffectivePolicy(enabled=True, whitelist=None, blacklist="x", refusal_message="no")


def _build(kind, ident, **kw):
    return _build_model(
        ident,
        kind,
        "https://api.anthropic.com" if kind == ProviderKind.ANTHROPIC else _URL,
        "k",
        **kw,
    )


# ── the guard ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls("wire test: the guard outside a turn")
async def test_guard_on_a_budgeted_anthropic_model_sends_no_thinking_and_forces_the_tool():
    captured: list[dict] = []

    async def fake_create(**kw):
        captured.append(kw)
        return BetaMessage(
            id="m",
            type="message",
            role="assistant",
            model=SONNET45,
            content=[
                BetaToolUseBlock(
                    type="tool_use",
                    id="t1",
                    name="policy_verdict",
                    input={"allowed": True, "reason": "ok"},
                )
            ],
            stop_reason="tool_use",
            usage=BetaUsage(input_tokens=1, output_tokens=1),
        )

    model = _build(ProviderKind.ANTHROPIC, SONNET45, thinking_budget_tokens=4096)
    model.client.beta.messages.create = fake_create
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")  # pydantic-ai's precedence warning must not fire
        await run_policy_guard("hi", POLICY, model, audit_event_id=None, seq=None)
    kw = captured[0]
    thinking = kw.get("thinking")
    assert not isinstance(thinking, dict) or thinking.get("type") != "enabled"
    assert kw["tool_choice"]["type"] != "auto"


@pytest.mark.parametrize(
    ("kind", "ident", "expected"),
    [
        (ProviderKind.ANTHROPIC, SONNET45, {"anthropic_thinking": {}}),
        (ProviderKind.GOOGLE, GEMINI, {"google_thinking_config": {}}),
        (ProviderKind.OPENROUTER, OR, {"openrouter_reasoning": {"effort": "none"}}),
    ],
)
def test_thinking_off_overrides_cancel_the_budgets_provider_key(kind, ident, expected):
    model = _build(kind, ident, thinking_budget_tokens=4096)
    assert thinking_off_overrides(model) == expected
    assert thinking_off_overrides(TrackedModel(model)) == expected  # through the wrapper


@pytest.mark.parametrize(("always", "effort"), [(False, "none"), (True, "low")])
def test_openrouter_off_form_mirrors_pydantic_ais_unified_false(always, effort):
    # models/openrouter.py L743-748: thinking=False is effort 'none', or 'low'
    # when the profile has thinking_always_enabled (reasoning is mandatory).
    model = _build(ProviderKind.OPENROUTER, OR, thinking_budget_tokens=4096)
    from pydantic_ai.profiles import ModelProfile

    model.__dict__["profile"] = ModelProfile(thinking_always_enabled=always)  # cached_property
    assert thinking_off_overrides(model) == {"openrouter_reasoning": {"effort": effort}}


def test_thinking_off_overrides_are_empty_without_a_budget_or_for_other_kinds():
    assert (
        thinking_off_overrides(_build(ProviderKind.ANTHROPIC, SONNET45, thinking_level="low")) == {}
    )
    assert thinking_off_overrides(_build(ProviderKind.OPENAI, "gpt-5", thinking_level="low")) == {}
    assert thinking_off_overrides(FunctionModel(lambda m, i: None)) == {}


@pytest.mark.asyncio
async def test_guard_settings_carry_the_overrides_beside_thinking_false():
    seen: list[dict] = []

    async def spy(agent, *a, **k):
        seen.append(dict(agent.model_settings))
        return SimpleNamespace(output=SimpleNamespace(allowed=True))

    for kind, ident, key in (
        (ProviderKind.GOOGLE, GEMINI, "google_thinking_config"),
        (ProviderKind.OPENROUTER, OR, "openrouter_reasoning"),
    ):
        model = _build(kind, ident, thinking_budget_tokens=4096)
        with patch("backend.agents.chat_policy.run_agent_with_retry_fallback", spy):
            await run_policy_guard("hi", POLICY, model, audit_event_id=None, seq=None)
        assert seen[-1]["thinking"] is False
        assert key in seen[-1]
        assert not seen[-1][key] or seen[-1][key] == {"effort": "none"}
    bare = _build(ProviderKind.GOOGLE, GEMINI, thinking_level="low")
    with patch("backend.agents.chat_policy.run_agent_with_retry_fallback", spy):
        await run_policy_guard("hi", POLICY, bare, audit_event_id=None, seq=None)
    assert seen[-1] == {"temperature": 0.0, "thinking": False}


# ── the call-level cap ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("kind", "ident", "kw", "budget"),
    [
        (ProviderKind.GOOGLE, GEMINI, {"thinking_budget_tokens": 3000}, 3000),
        (ProviderKind.OPENROUTER, OR, {"thinking_budget_tokens": 3000}, 3000),
        (ProviderKind.ANTHROPIC, SONNET45, {"thinking_budget_tokens": 3000}, 3000),
        (ProviderKind.ANTHROPIC, SONNET45, {"thinking_level": "minimal"}, 1024),
        (ProviderKind.ANTHROPIC, SONNET45, {"thinking_level": "high"}, 16384),
        (ProviderKind.ANTHROPIC, SONNET5, {"thinking_level": "high"}, None),  # adaptive
        (ProviderKind.ANTHROPIC, SONNET45, {"thinking_level": "off"}, None),
        (ProviderKind.ANTHROPIC, SONNET45, {}, None),
        (ProviderKind.GOOGLE, GEMINI, {"thinking_level": "high"}, None),
        (ProviderKind.OPENAI, "gpt-5", {"thinking_level": "high"}, None),
    ],
)
def test_sent_thinking_budget_is_the_one_source(kind, ident, kw, budget):
    model = _build(kind, ident, **kw)
    assert sent_thinking_budget(model) == budget
    assert sent_thinking_budget(TrackedModel(model)) == budget


@pytest.mark.parametrize(
    ("kind", "ident", "kw", "capped"),
    [
        (ProviderKind.ANTHROPIC, SONNET45, {"thinking_budget_tokens": 3000}, False),
        (ProviderKind.GOOGLE, GEMINI, {"thinking_budget_tokens": 3000}, False),
        (ProviderKind.OPENROUTER, OR, {"thinking_budget_tokens": 3000}, False),
        (ProviderKind.ANTHROPIC, SONNET45, {"thinking_level": "minimal"}, False),
        (ProviderKind.ANTHROPIC, SONNET5, {"thinking_level": "high"}, True),
        (ProviderKind.OPENAI, "gpt-5", {}, True),
        (ProviderKind.ANTHROPIC, SONNET45, {}, True),
    ],
)
def test_the_title_call_cap_is_omitted_when_a_thinking_budget_is_sent(kind, ident, kw, capped):
    for model in (_build(kind, ident, **kw), TrackedModel(_build(kind, ident, **kw))):
        settings = title_model_settings(model, [])
        assert ("max_tokens" in settings) is capped
        if capped:
            assert settings["max_tokens"] == TITLE_MAX_TOKENS


def test_a_budgeted_backup_also_drops_the_cap():
    plain = _build(ProviderKind.OPENAI, "gpt-5")
    budgeted = _build(ProviderKind.GOOGLE, GEMINI, thinking_budget_tokens=3000)
    assert "max_tokens" not in title_model_settings(plain, [budgeted])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "ident", "kw", "capped"),
    [
        (ProviderKind.GOOGLE, GEMINI, {"thinking_budget_tokens": 3000}, False),
        (ProviderKind.ANTHROPIC, SONNET45, {"thinking_level": "minimal"}, False),
        (ProviderKind.OPENAI, "gpt-5", {}, True),
    ],
)
async def test_the_summariser_sends_its_cap_only_without_a_thinking_budget(kind, ident, kw, capped):
    seen: list[dict] = []

    async def spy(agent, *a, **k):
        seen.append(dict(agent.model_settings))
        return SimpleNamespace(output="summary")

    summary = object.__new__(RollingSummary)
    summary.max_tokens = 2000
    row = SimpleNamespace(sequence=1, role="user", content="hello")
    model = _build(kind, ident, **kw)
    with patch("backend.agents.llm.run_agent_with_retry_fallback", spy):
        await summary._summarise(
            model,
            [],
            None,
            [row],
            per_message_chars=100,
            audit_event_id=None,
            seq=None,
            usage_out=None,
        )
    assert ("max_tokens" in seen[0]) is capped
    if capped:
        assert seen[0]["max_tokens"] == 2000


# ── a stale budget, and the defensive profile clause ─────────────────────────


def test_a_stale_budget_on_an_unsupported_model_warns_once_per_build(caplog):
    with caplog.at_level(logging.WARNING, logger="backend.providers.registry"):
        model = _build_model(
            "gpt-5",
            ProviderKind.OPENAI,
            _URL,
            "k",
            thinking_level="low",
            thinking_budget_tokens=4096,
            model_id="11111111-1111-1111-1111-111111111111",
            display_name="My GPT",
        )
    assert model.settings == {"thinking": "low"}
    warnings_ = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings_) == 1
    text = warnings_[0].getMessage()
    assert "11111111-1111-1111-1111-111111111111" in text and "My GPT" in text
    assert "4096" not in text and "gpt-5" not in text


def test_the_disallows_budget_clause_alone_makes_a_model_unsupported():
    stub = {
        "anthropic_supports_adaptive_thinking": False,
        "anthropic_disallows_budget_thinking": True,
    }
    with patch("backend.providers.thinking_budget.anthropic_model_profile", return_value=stub):
        assert thinking_budget_support("anthropic", "whatever") is False
    with patch("backend.providers.thinking_budget.anthropic_model_profile", return_value={}):
        assert thinking_budget_support("anthropic", "whatever") is True


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls("wire test: the guard outside a turn")
async def test_guard_backup_with_a_budget_does_not_think_either():
    from backend.agents.llm import Backup

    seen: list[dict] = []

    async def fake_create(**kw):
        seen.append(kw)
        return BetaMessage(
            id="m",
            type="message",
            role="assistant",
            model=SONNET45,
            content=[
                BetaToolUseBlock(
                    type="tool_use",
                    id="t1",
                    name="policy_verdict",
                    input={"allowed": True, "reason": "ok"},
                )
            ],
            stop_reason="tool_use",
            usage=BetaUsage(input_tokens=1, output_tokens=1),
        )

    primary = _build(ProviderKind.ANTHROPIC, SONNET45)  # no budget
    primary.client.beta.messages.create = fake_create
    backup_model = _build(ProviderKind.ANTHROPIC, SONNET45, thinking_budget_tokens=4096)
    backup_model.client.beta.messages.create = fake_create
    import warnings

    from pydantic_ai import Agent

    # Run the agent on the budgeted backup directly, the way the fallback walk does
    # (`agent.run(model=backup.model)`), with the guard's own agent settings.
    captured: dict[str, Any] = {}

    async def spy(agent, *a, backups=(), **k):
        captured["settings"] = dict(agent.model_settings)
        return SimpleNamespace(output=SimpleNamespace(allowed=True))

    with patch("backend.agents.chat_policy.run_agent_with_retry_fallback", spy):
        await run_policy_guard(
            "hi", POLICY, primary, audit_event_id=None, seq=None, backups=[Backup.of(backup_model)]
        )
    assert captured["settings"]["anthropic_thinking"] == {}
    assert captured["settings"]["thinking"] is False

    # And on the wire: the agent with those settings, run on the backup.
    from pydantic_ai import ToolOutput

    from backend.agents.chat_policy import _PolicyVerdict

    agent = Agent(
        primary,
        output_type=ToolOutput(_PolicyVerdict, name="policy_verdict", strict=True),
        model_settings=captured["settings"],
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await agent.run("hi", model=backup_model)
    kw = seen[-1]
    thinking = kw.get("thinking")
    assert not isinstance(thinking, dict) or thinking.get("type") != "enabled"
    assert kw["tool_choice"]["type"] != "auto"


@pytest.mark.parametrize("mandatory_first", [True, False])
def test_low_wins_over_none_across_several_openrouter_models(mandatory_first):
    from pydantic_ai.profiles import ModelProfile

    mandatory = _build(ProviderKind.OPENROUTER, OR, thinking_budget_tokens=4096)
    mandatory.__dict__["profile"] = ModelProfile(thinking_always_enabled=True)
    optional = _build(ProviderKind.OPENROUTER, OR, thinking_budget_tokens=4096)
    optional.__dict__["profile"] = ModelProfile(thinking_always_enabled=False)
    models = (mandatory, optional) if mandatory_first else (optional, mandatory)
    # Whatever the order, the mandatory-reasoning model's form is the one sent.
    assert thinking_off_overrides(*models) == {"openrouter_reasoning": {"effort": "low"}}
