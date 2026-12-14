"""Read the per-run prompt a FunctionModel received.

Agents pass their prompt as ``instructions=``: pydantic-ai attaches it to the
request being sent (``ModelRequest.instructions``) and re-sends it on every
request, history or not. A ``system_prompt=`` would instead appear as a
``SystemPromptPart`` and only on a run with an empty history.
"""

from __future__ import annotations

from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart


def prompt_of(messages: list[ModelMessage]) -> str:
    """The prompt the model is sent with this request: the standing system
    parts of the request plus the current request's ``instructions``."""
    parts = [
        p.content
        for m in messages
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, SystemPromptPart)
    ]
    last = next((m for m in reversed(messages) if isinstance(m, ModelRequest)), None)
    if last is not None and last.instructions:
        parts.append(last.instructions)
    return "\n\n".join(parts)


def strict_prompt_of(messages: list[ModelMessage]) -> str:
    """``prompt_of`` for tests that need the prompt sent exactly once: the
    request carries NO ``SystemPromptPart`` (the invariant is ``instructions``
    only), so the prompt can neither be doubled nor be the
    first-turn-only kind."""
    assert not any(
        isinstance(p, SystemPromptPart)
        for m in messages
        if isinstance(m, ModelRequest)
        for p in m.parts
    ), "a SystemPromptPart was sent; per-run prompts must be instructions="
    return prompt_of(messages)
