"""``assemble_subagent_system_prompt`` — the pure
three-part assembly, including the consult_persona paragraph the
integration tests (``test_persona_prompt_assembly.py``) don't reach.
"""

import pytest

from backend.agents.groups.base import (
    _CONSULT_RULES,
    _DEFAULT_FRAMING,
    _TOOL_USE_RULES,
    assemble_subagent_system_prompt,
    assemble_tool_less_system_prompt,
)
from backend.constants import CONTINUE_ANSWER_INSTRUCTION, MARKDOWN_FORMAT_INSTRUCTION

# The legacy prompt shape with the consult paragraph: framing + " " + rules,
# then "\n\n" + the consult paragraph — whose wording names PERSONAS again
# (consult targets are the conversation's other
# personas); the rest is byte-identical to the earlier prompt.
BASE_CONSULT_PROMPT = (
    "You are a specialist assistant. Use the available tools to fulfil the "
    "user's request. You may call more than one tool in sequence when a "
    "prerequisite call is needed (for example, a tool that lists valid values "
    "before the tool that uses them) — you are not limited to one call. Only "
    "call a tool when its use is justified by the user's request; you must use "
    "at least one tool to make progress on the request rather than answering "
    "from your own knowledge. "
    "Once you have what you need, write the answer for the user — never write a "
    "tool/function call, its arguments or raw JSON as text instead of making the "
    "call; use a code block only for actual code or data the answer needs.\n\n"
    "IMPORTANT: When the user's message contains a note such as "
    '"[The user attached N image(s).]", an image IS already attached. '
    "Do NOT request the user to provide an image — call the appropriate tool "
    "and pass the available information as arguments.\n\n"
    "IMPORTANT: If your tool call(s) failed or you were unable to complete the "
    "request, say so honestly in your response. Never claim an action succeeded "
    "(e.g. that something was imported, created, sent, or changed) when the tool "
    "that would have performed it did not succeed.\n\n"
    "If the user's request falls outside what your own tools can do but "
    "one of the personas listed for consult_persona could handle it, call "
    "consult_persona with a clear question and use the answer to inform your "
    "OWN reply to the user — you answer the user yourself, in your own words; "
    "never tell the user to go ask that persona themselves."
    "\n\n" + MARKDOWN_FORMAT_INSTRUCTION
)


def test_empty_persona_prompt_with_consult_is_the_base_prompt_plus_the_markdown_rule():
    assert (
        assemble_subagent_system_prompt(persona_prompt="", skill_instructions="", consultable=True)
        == BASE_CONSULT_PROMPT
    )


def test_markdown_rule_is_last_after_the_consult_paragraph():
    prompt = assemble_subagent_system_prompt(
        persona_prompt="Be Ada.",
        skill_instructions="Instructions for this task:\nX",
        consultable=True,
    )
    assert prompt == (
        f"Be Ada.\n\nInstructions for this task:\nX\n\n{_TOOL_USE_RULES}\n\n"
        f"{_CONSULT_RULES}\n\n{MARKDOWN_FORMAT_INSTRUCTION}"
    )


def test_empty_persona_prompt_with_instructions_keeps_the_default_framing_first():
    prompt = assemble_subagent_system_prompt(
        persona_prompt="   ", skill_instructions="BLOCK", consultable=False
    )
    assert (
        prompt
        == f"{_DEFAULT_FRAMING}\n\nBLOCK\n\n{_TOOL_USE_RULES}\n\n{MARKDOWN_FORMAT_INSTRUCTION}"
    )


# The one fixed formatting rule, pinned byte for byte, and
# every answering prompt ends with it.
def test_markdown_format_instruction_text_is_pinned():
    assert MARKDOWN_FORMAT_INSTRUCTION == (
        "Format answers with Markdown where it helps: headings for sections, tables "
        "for tabular data, lists for steps. Never use raw HTML or images."
    )


def test_every_subagent_prompt_variant_ends_with_the_markdown_rule():
    for persona_direct in (False, True):
        for consultable in (False, True):
            prompt = assemble_subagent_system_prompt(
                persona_prompt="Be Ada.",
                skill_instructions="",
                consultable=consultable,
                persona_direct=persona_direct,
                environments="ENV BLOCK",
            )
            assert prompt.endswith(f"\n\n{MARKDOWN_FORMAT_INSTRUCTION}")
            assert prompt.count(MARKDOWN_FORMAT_INSTRUCTION) == 1


def test_tool_less_prompt_ends_with_the_markdown_rule_in_each_variant():
    for gathered in (False, True):
        for unavailable in (False, True):
            for visible in (False, True):
                prompt = assemble_tool_less_system_prompt(
                    persona_prompt="Be Ada.",
                    task_prompt="",
                    tools_unavailable=unavailable,
                    attachments_visible=visible,
                    gathered_results=gathered,
                )
                assert prompt.endswith(f" {MARKDOWN_FORMAT_INSTRUCTION}")
                assert prompt.count(MARKDOWN_FORMAT_INSTRUCTION) == 1


def test_a_continue_prompt_keeps_the_markdown_rule():
    """The Continue call's instructions are the tool-less prompt plus
    ``CONTINUE_ANSWER_INSTRUCTION`` (``PersonaSubagent.continue_answer``)."""
    prompt = assemble_tool_less_system_prompt(
        persona_prompt="Be Ada.",
        task_prompt="",
        tools_unavailable=False,
        attachments_visible=False,
    )
    assert MARKDOWN_FORMAT_INSTRUCTION in f"{prompt} {CONTINUE_ANSWER_INSTRUCTION}"


def test_no_answering_prompt_asks_for_plain_prose_or_forbids_code_fences():
    """The old rules contradicted the Markdown rule."""
    from backend.agents.groups import base

    prompts = [
        assemble_subagent_system_prompt(
            persona_prompt="", skill_instructions="", consultable=True, persona_direct=direct
        )
        for direct in (False, True)
    ] + [
        assemble_tool_less_system_prompt(
            persona_prompt="",
            task_prompt="",
            tools_unavailable=True,
            attachments_visible=True,
            gathered_results=gathered,
        )
        for gathered in (False, True)
    ]
    for rules in (
        base._TOOL_USE_RULES,
        base._PERSONA_TOOL_USE_RULES,
        base._TOOL_LESS_RULES,
        base._GATHERED_RESULTS_RULES,
        *prompts,
    ):
        assert "code fences" not in rules
        assert "plain natural-language prose" not in rules


# ---------------------------------------------------------------------------
# The answer detail level: one fixed sentence per level, right before the Markdown rule,
# exactly once; nothing at all when no level is set.
# ---------------------------------------------------------------------------

from backend.constants import DETAIL_LEVEL_INSTRUCTIONS  # noqa: E402

LEVELS = ("plain", "balanced", "technical")


def _subagent(**kw) -> str:
    return assemble_subagent_system_prompt(
        persona_prompt="Be Ada.",
        skill_instructions="Instructions for this task:\nX",
        consultable=True,
        environments="ENV BLOCK",
        **kw,
    )


def _tool_less(**kw) -> str:
    return assemble_tool_less_system_prompt(
        persona_prompt="Be Ada.",
        task_prompt="TASK",
        tools_unavailable=True,
        attachments_visible=True,
        **kw,
    )


def test_unset_level_is_byte_identical_to_the_prompt_without_the_argument():
    assert _subagent(detail_level=None) == _subagent()
    assert _tool_less(detail_level=None) == _tool_less()
    # ... and to the prompts as they were before the level existed.
    assert _subagent() == (
        f"Be Ada.\n\nInstructions for this task:\nX\n\n{_TOOL_USE_RULES}\n\n{_CONSULT_RULES}"
        f"\n\nENV BLOCK\n\n{MARKDOWN_FORMAT_INSTRUCTION}"
    )
    assert BASE_CONSULT_PROMPT == assemble_subagent_system_prompt(
        persona_prompt="", skill_instructions="", consultable=True, detail_level=None
    )


@pytest.mark.parametrize("level", LEVELS)
def test_subagent_prompt_puts_the_level_after_the_tool_rules_before_the_markdown_rule(level):
    sentence = DETAIL_LEVEL_INSTRUCTIONS[level]
    prompt = _subagent(detail_level=level)
    assert prompt == (
        f"Be Ada.\n\nInstructions for this task:\nX\n\n{_TOOL_USE_RULES}\n\n{_CONSULT_RULES}"
        f"\n\nENV BLOCK\n\n{sentence}\n\n{MARKDOWN_FORMAT_INSTRUCTION}"
    )
    assert prompt.count(sentence) == 1 and prompt.count(MARKDOWN_FORMAT_INSTRUCTION) == 1
    # The other two levels' sentences never appear.
    assert not any(DETAIL_LEVEL_INSTRUCTIONS[o] in prompt for o in LEVELS if o != level)


@pytest.mark.parametrize("level", LEVELS)
def test_legacy_framing_prompt_keeps_the_level_inside_the_rules(level):
    sentence = DETAIL_LEVEL_INSTRUCTIONS[level]
    prompt = assemble_subagent_system_prompt(
        persona_prompt="", skill_instructions="", consultable=False, detail_level=level
    )
    assert prompt == (
        f"{_DEFAULT_FRAMING} {_TOOL_USE_RULES}\n\n{sentence}\n\n{MARKDOWN_FORMAT_INSTRUCTION}"
    )


@pytest.mark.parametrize("level", LEVELS)
def test_tool_less_prompt_in_each_variant_ends_with_level_then_markdown_once(level):
    sentence = DETAIL_LEVEL_INSTRUCTIONS[level]
    for gathered in (False, True):
        for unavailable in (False, True):
            for visible in (False, True):
                prompt = assemble_tool_less_system_prompt(
                    persona_prompt="Be Ada.",
                    task_prompt="",
                    tools_unavailable=unavailable,
                    attachments_visible=visible,
                    gathered_results=gathered,
                    detail_level=level,
                )
                assert prompt.endswith(f" {sentence} {MARKDOWN_FORMAT_INSTRUCTION}")
                assert prompt.count(sentence) == 1
                assert prompt.count(MARKDOWN_FORMAT_INSTRUCTION) == 1


def test_a_continue_prompt_keeps_the_level_before_the_markdown_rule():
    prompt = assemble_tool_less_system_prompt(
        persona_prompt="Be Ada.",
        task_prompt="",
        tools_unavailable=False,
        attachments_visible=False,
        detail_level="plain",
    )
    full = f"{prompt} {CONTINUE_ANSWER_INSTRUCTION}"
    plain = DETAIL_LEVEL_INSTRUCTIONS["plain"]
    assert (
        full.index(plain)
        < full.index(MARKDOWN_FORMAT_INSTRUCTION)
        < full.index(CONTINUE_ANSWER_INSTRUCTION)
    )
