"""The turn's coarse progress: what the compact (non-detailed)
bubble says while a turn runs - "Using Gmail...", "Reading the results...".

A turn's engine code calls ``emit_progress`` at a few fixed points; the chat
turn installs ``_progress_cb`` (the same per-turn ``ContextVar`` shape as
``_trace_stream_cb`` / ``_text_chunk_cb``) and turns each call into one
``progress`` frame, whatever the Detailed view setting. Outside a chat turn
(an automation step, a direct call) no callback is set and the call does
nothing.

Redaction: a progress call carries a closed *kind* and, at most, the display
name of the MCP server / environment (``using_tool``, emitted only AFTER the
access check allowed the call, so a denied call names nothing)
or of the consulted persona (``consulting``, the name the ``consult`` frame
already sends). Never a tool name, an argument, a result or a skill name.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from enum import StrEnum


class ProgressKind(StrEnum):
    """What the turn is doing right now (the ``progress`` frame's ``kind``)."""

    # The Supervisor is choosing between two or more personas.
    ROUTING = "routing"
    # The router is deciding whether another persona should answer, after one did (a chained
    # turn); the client draws "Choosing the next persona…" between the bubbles.
    ROUTING_NEXT = "routing_next"
    # A model call is under way and no tool is running.
    THINKING = "thinking"
    # A tool call has started (carries ``server_name``).
    USING_TOOL = "using_tool"
    # A tool returned and the next model call has not streamed text yet.
    READING_RESULTS = "reading_results"
    # Another persona is being consulted (carries ``persona_name``).
    CONSULTING = "consulting"


ProgressCallback = Callable[[ProgressKind, str | None, str | None], Awaitable[None]]

_progress_cb: ContextVar[ProgressCallback | None] = ContextVar("_progress_cb", default=None)


async def emit_progress(
    kind: ProgressKind, *, server_name: str | None = None, persona_name: str | None = None
) -> None:
    """Tell the turn what it is doing now. Never raises: progress is a
    courtesy and must not affect the turn."""
    cb = _progress_cb.get()
    if cb is None:
        return
    try:
        await cb(kind, server_name, persona_name)
    except Exception:  # pragma: no cover - a failed courtesy frame
        return
