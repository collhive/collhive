"""How much of one tool result a model is sent.

``resolve_tool_result_limit`` turns a model's two settings — its context window
and the admin's optional "Max tool result size" — into the number of
characters one tool result may be before the loop cuts it
(``backend.agents.tool_result_cap``). No database or pydantic-ai import: a leaf
the registry (which tags every built model with the result) and the admin
validation both use.
"""

from __future__ import annotations

from backend.constants import (
    CHARS_PER_TOKEN,
    TOOL_RESULT_AUTO_CONTEXT_SHARE,
    TOOL_RESULT_AUTO_MAX_CHARS,
    TOOL_RESULT_AUTO_MIN_CHARS,
    TOOL_RESULT_AUTO_NO_WINDOW_CHARS,
)


def automatic_tool_result_limit(context_window: int | None) -> int:
    """The automatic limit: a share of the context window, in characters,
    clamped; a fixed size when the window is not set."""
    if context_window is None or context_window <= 0:
        return TOOL_RESULT_AUTO_NO_WINDOW_CHARS
    chars = int(context_window * TOOL_RESULT_AUTO_CONTEXT_SHARE * CHARS_PER_TOKEN)
    return max(TOOL_RESULT_AUTO_MIN_CHARS, min(TOOL_RESULT_AUTO_MAX_CHARS, chars))


def resolve_tool_result_limit(context_window: int | None, override: int | None) -> int:
    """The characters of one tool result sent to a model: the admin's value
    when set, else the automatic one."""
    if override is not None:
        return override
    return automatic_tool_result_limit(context_window)


def context_window_chars(context_window: int) -> int:
    """The context window expressed in characters — the ceiling a set limit
    must stay below."""
    return context_window * CHARS_PER_TOKEN
