"""Detached chat turns: the turn runner interface and its
in-process implementation. ``get_turn_runner()`` is the process's runner."""

from __future__ import annotations

from backend.turns.in_process import InProcessTurnRunner
from backend.turns.runner import (
    FrameSubscriber,
    RunnerClosingError,
    TurnAddress,
    TurnBody,
    TurnContext,
    TurnInProgressError,
    TurnRequest,
    TurnRunner,
    TurnSnapshot,
    UserControlHandler,
)

_runner: TurnRunner | None = None


def get_turn_runner() -> TurnRunner:
    """The process's turn runner, created on first use."""
    global _runner
    if _runner is None:
        _runner = InProcessTurnRunner()
    return _runner


def set_turn_runner(runner: TurnRunner | None) -> None:
    """Replace the process's runner (tests; ``None`` resets it)."""
    global _runner
    _runner = runner


__all__ = [
    "FrameSubscriber",
    "InProcessTurnRunner",
    "RunnerClosingError",
    "TurnAddress",
    "TurnBody",
    "TurnContext",
    "TurnInProgressError",
    "TurnRequest",
    "TurnRunner",
    "TurnSnapshot",
    "UserControlHandler",
    "get_turn_runner",
    "set_turn_runner",
]
