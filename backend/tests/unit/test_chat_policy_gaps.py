"""Additional unit tests for chat-policy guard (enforcement gaps).

These tests extend test_chat_policy.py with cases NOT already covered by the
existing 20 tests.  They are kept in a separate file to avoid modifying the
existing passing test file.

Gaps filled:
  G1  _build_guard_system_prompt: whitelist-only prompt must NOT include any
      "BLACKLIST" section string (the existing test uses a weak OR assertion).
  G2  _build_guard_system_prompt: blacklist-only prompt must NOT include any
      "WHITELIST" section header (separate from "WHITELIST + BLACKLIST").
  G3  resolve_effective_policy: global enabled + whitelist-only (no blacklist)
      returns EffectivePolicy with correct whitelist and None blacklist.

(G4-G6 covered the per-role chat policy row, removed with roles; the profile's equivalents live in
test_chat_policy_profile.py.)
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from backend.agents.chat_policy import (
    EffectivePolicy,
    _build_guard_system_prompt,
    resolve_effective_policy,
)


@pytest.fixture(autouse=True)
def _no_security_profile():
    """These tests mock the DB for the global layer; the
    user has no security profile (its precedence is covered against a real
    database in test_chat_policy_profile.py)."""
    with patch(
        "backend.agents.chat_policy._chat_policy.get_user_security_profile",
        new=AsyncMock(return_value=None),
    ):
        yield


# ---------------------------------------------------------------------------
# Helpers (mirror test_chat_policy.py helpers)
# ---------------------------------------------------------------------------


def _make_policy(
    *,
    whitelist: str | None = None,
    blacklist: str | None = None,
    refusal_message: str = "Blocked.",
) -> EffectivePolicy:
    return EffectivePolicy(
        enabled=True,
        whitelist=whitelist,
        blacklist=blacklist,
        refusal_message=refusal_message,
    )


# ---------------------------------------------------------------------------
# G1 — whitelist-only prompt must NOT include a BLACKLIST section
# ---------------------------------------------------------------------------


def test_system_prompt_whitelist_only_contains_no_blacklist_section():
    """Whitelist-only prompt must not contain 'BLACKLIST ONLY' or 'BLACKLIST +' text.

    The existing test uses `assert "BLACKLIST" not in prompt.upper() OR
    "WHITELIST + BLACKLIST" not in prompt` which is a disjunction and doesn't
    guarantee absence.  This test uses stronger AND-style assertions.
    """
    policy = _make_policy(whitelist="HR and benefits topics", blacklist=None)
    prompt = _build_guard_system_prompt(policy)

    assert "WHITELIST ONLY" in prompt, "Whitelist-only section header should be present"
    # Must NOT contain the blacklist-only or combined section headers
    assert "BLACKLIST ONLY" not in prompt, "Blacklist-only header must not appear"
    assert "WHITELIST + BLACKLIST" not in prompt, "Combined header must not appear"
    # The actual blacklist text variable must not be in the prompt
    assert "forbidden topics" not in prompt.lower(), (
        "Forbidden-topics instruction must not appear in whitelist-only prompt"
    )


# ---------------------------------------------------------------------------
# G2 — blacklist-only prompt must NOT include a WHITELIST section header
# ---------------------------------------------------------------------------


def test_system_prompt_blacklist_only_contains_no_whitelist_section():
    """Blacklist-only prompt must not contain 'WHITELIST ONLY' or 'WHITELIST + BLACKLIST'."""
    policy = _make_policy(whitelist=None, blacklist="Competitor products")
    prompt = _build_guard_system_prompt(policy)

    assert "BLACKLIST ONLY" in prompt, "Blacklist-only section header should be present"
    assert "WHITELIST ONLY" not in prompt, "Whitelist-only header must not appear"
    assert "WHITELIST + BLACKLIST" not in prompt, "Combined header must not appear"
    # Must not contain 'allowed topics' text (that belongs to whitelist sections)
    assert "allowed topics:" not in prompt.lower(), (
        "Allowed-topics list must not appear in blacklist-only prompt"
    )


# ---------------------------------------------------------------------------
# G3 — global enabled + whitelist-only → EffectivePolicy with correct fields
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_policy_global_with_whitelist_only():
    """Global policy enabled + only whitelist set → EffectivePolicy.blacklist is None."""
    fake_config = MagicMock()
    fake_config.chat_policy_enabled = True
    fake_config.chat_policy_whitelist = "HR and benefits topics"
    fake_config.chat_policy_blacklist = None
    fake_config.chat_policy_refusal_message = "Sorry, restricted."

    fake_user = MagicMock()

    async def fake_get(model_cls, pk):
        if "SystemConfig" in str(model_cls):
            return fake_config
        if "User" in str(model_cls):
            return fake_user
        return None

    db = AsyncMock()
    db.get = AsyncMock(side_effect=fake_get)

    # No security profile
    fake_result = MagicMock()
    fake_result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=fake_result)

    result = await resolve_effective_policy(uuid4(), db)

    assert result is not None
    assert result.enabled is True
    assert result.whitelist == "HR and benefits topics"
    assert result.blacklist is None
    assert result.refusal_message == "Sorry, restricted."
