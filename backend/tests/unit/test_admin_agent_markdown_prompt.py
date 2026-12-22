"""The Studio Assistant's answer is drawn as Markdown by its panel, so its
system prompt asks for Markdown and closes with the shared formatting rule."""

from __future__ import annotations

from backend.admin_agent.agent import _TOOLS_SYSTEM_PROMPT
from backend.constants import MARKDOWN_FORMAT_INSTRUCTION


def test_the_admin_prompt_ends_with_the_markdown_rule_once():
    assert _TOOLS_SYSTEM_PROMPT.endswith(f"\n\n{MARKDOWN_FORMAT_INSTRUCTION}")
    assert _TOOLS_SYSTEM_PROMPT.count(MARKDOWN_FORMAT_INSTRUCTION) == 1


def test_the_admin_prompt_no_longer_asks_for_plain_text():
    assert "plain text" not in _TOOLS_SYSTEM_PROMPT.lower()
    assert "then answer using its result" in _TOOLS_SYSTEM_PROMPT


def test_the_admin_prompt_names_the_studio_assistant():
    assert _TOOLS_SYSTEM_PROMPT.startswith("You are the Studio Assistant")
    assert "admin assistant" not in _TOOLS_SYSTEM_PROMPT.lower()
