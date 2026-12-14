"""Per-turn tool-call limits.

A persona carries an optional HARD tool-call limit
(``personas.tool_call_hard_limit``, NULL = off = unlimited) and an
optional SOFT one (``personas.tool_call_soft_limit``, NULL = never ask). An
automation step runs under its own persona setting
(``personas.automation_tool_call_hard_limit``), never these. This module owns the
two decisions built on them:

- ``effective_tool_call_limits`` — which limits a turn runs under: the
  LOWEST hard limit and the LOWEST soft limit across the conversation's
  selected personas, counting only the limits that are set (no hard limit at
  all when none sets one). The ONE
  function that decides it; ``Supervisor.run`` calls it with the live
  selection, an invoked skill included (its persona is one of them).

A persona also carries a FAILURE limit (``personas.tool_failure_retry_limit``):
how many failed tool calls IN A ROW (across all tools
of the answer, a success resets the count) the answer tolerates before it
stops with the failing tool's own error. It applies whether or not a hard
limit is set; the answer stops at whichever comes first.

- ``ToolCallBudget`` — the turn's mutable budget state, shared by the
  persona's run and a nested consult run (one budget per answer): the
  limits, the employee-facing ``ask`` callback (``None`` = nobody to ask,
  so the soft limit is ignored — an automation step, a direct call), and
  whether the one soft-limit question was already asked and how it ended.

The enforcement itself lives in the chokepoint
(``PersonaSubagent._enforce_tool_budget`` in ``backend/agents/groups/base.py``),
the single place every tool call and consult passes through.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from backend.agents.exceptions import TurnPausedError
from backend.constants import DEFAULT_TOOL_CALL_HARD_LIMIT, DEFAULT_TOOL_FAILURE_RETRY_LIMIT

logger = logging.getLogger(__name__)

#: How the soft-limit pause ended: the employee chose Continue or Stop here,
#: or the prompt could not be delivered (which counts as Stop). ``timeout`` is
#: what a chat turn used to record when nobody answered in time; a chat turn
#: no longer times out, the value stays for old rows.
PauseOutcome = Literal["continue", "stop", "timeout"]

#: Why a run stopped before it finished: the hard limit, or the soft-limit
#: pause ending in Stop (``stop``) or no answer (``timeout``).
StopReason = Literal["limit", "stop", "timeout"]

#: Asks the employee whether to continue: ``(calls_made, soft_limit,
#: hard_limit) -> True`` (continue), ``False`` (stop here) or ``None`` (the
#: prompt could not be delivered); ``hard_limit`` is ``None`` when the turn
#: has no hard limit. Supplied by the chat endpoint (``backend/api/chat.py``),
#: never by an automation. A chat turn's callback never returns: it raises
#: ``TurnPausedError`` - the turn pauses, holds no task, and is resumed with
#: the employee's answer as a new attempt.
AskToContinue = Callable[[int, int, int | None], Awaitable[bool | None]]


@dataclass(frozen=True)
class ToolCallLimits:
    """One persona's limits, or a turn's effective ones. ``hard`` is ``None``
    when there is no hard limit (unlimited); ``soft`` is ``None`` when no
    question is asked, and when set it is below ``hard`` (if any).
    ``failure_limit`` is the most failed tool calls in a row (always set)."""

    hard: int | None
    soft: int | None = None
    failure_limit: int = DEFAULT_TOOL_FAILURE_RETRY_LIMIT


def effective_tool_call_limits(limits: Iterable[ToolCallLimits]) -> ToolCallLimits:
    """The limits a turn runs under, from its personas' own:
    the lowest hard limit among the personas that set one (a persona with it
    off contributes none; all off = no hard limit, unlimited), and the lowest
    soft limit among the personas that set one (``None`` when none does). A
    soft limit at or above the effective hard limit can never fire first, so it
    is dropped (``None``) — e.g. personas soft 9 / hard 10 and soft — / hard 5
    give hard 5, no soft; with no effective hard limit a soft one stays. The
    failure limit is the lowest across the personas (every persona sets one).

    An empty input is unreachable in production (a turn always has at least one
    selected persona — ``Supervisor.run`` refuses an empty selection earlier);
    it returns the defaults so the function is total."""
    limits = list(limits)
    if not limits:
        return ToolCallLimits(hard=DEFAULT_TOOL_CALL_HARD_LIMIT)
    hards = [item.hard for item in limits if item.hard is not None]
    hard = min(hards) if hards else None
    softs = [item.soft for item in limits if item.soft is not None]
    soft = min(softs) if softs else None
    if soft is not None and hard is not None and soft >= hard:
        soft = None
    return ToolCallLimits(
        hard=hard, soft=soft, failure_limit=min(item.failure_limit for item in limits)
    )


#: The services whose target refused the employee's credential in
#: the automation run in progress: set once by ``run_graph`` and shared by the
#: budget of every AI step of the run (``ToolCallBudget.hard_only``), so a later
#: step - or the next item of a loop - is refused before dispatch too.
run_rejected_services: ContextVar[set[UUID] | None] = ContextVar(
    "run_rejected_services", default=None
)


@contextmanager
def rejected_services_scope() -> Iterator[set[UUID]]:
    """One automation run's ``run_rejected_services`` for the block."""
    scoped: set[UUID] = set()
    token = run_rejected_services.set(scoped)
    try:
        yield scoped
    finally:
        run_rejected_services.reset(token)


@dataclass
class ToolCallBudget:
    """One answer's tool-call budget, shared by the persona's run and a
    nested consult run (``PersonaSubagent.run(budget=...)``).

    ``ask`` is the employee-facing prompt; without one the soft limit is
    ignored (an automation step — nobody to ask — and a direct call), so
    only the hard limit applies. ``asked`` makes the question once per
    answer (decision 2026-10-08): after Continue the loop runs on to the
    hard limit without asking again. ``stopped`` is set when the pause
    ended in Stop or a timeout, so every later call of the answer — the
    nested run's or the outer's — is refused at once."""

    limits: ToolCallLimits
    ask: AskToContinue | None = None
    asked: bool = False
    stopped: StopReason | None = None
    #: Failed tool calls in a row so far this answer — across every tool, the
    #: persona's run and a nested consult run alike (one budget per answer). A
    #: success resets it.
    failures_in_a_row: int = 0
    #: Ids of the services whose target system refused the
    #: employee's credential this answer. A later call to ANY tool of such a
    #: service is refused before it is dispatched, so a stale password is never
    #: sent twice (an AD account would lock).
    rejected_services: set[UUID] = field(default_factory=set)

    @classmethod
    def hard_only(
        cls, hard: int | None, failure_limit: int = DEFAULT_TOOL_FAILURE_RETRY_LIMIT
    ) -> ToolCallBudget:
        """A budget with only a hard limit (``None`` = unlimited), a failure
        limit and nobody to ask — an automation step's run, or a run called
        without a budget."""
        scoped = run_rejected_services.get()
        return cls(
            ToolCallLimits(hard=hard, failure_limit=failure_limit),
            rejected_services=scoped if scoped is not None else set(),
        )

    @property
    def failure_limit(self) -> int:
        """The most failed tool calls in a row this answer tolerates."""
        return self.limits.failure_limit

    def record_success(self) -> None:
        """A tool call succeeded: the failures-in-a-row count starts over."""
        self.failures_in_a_row = 0

    def record_failure(self) -> bool:
        """A tool call failed; True when that was the ``failure_limit``-th in
        a row, i.e. the answer must stop with this failure's own error."""
        self.failures_in_a_row += 1
        return self.failures_in_a_row >= self.failure_limit

    @property
    def hard(self) -> int | None:
        """The hard limit, or ``None`` when the answer has none."""
        return self.limits.hard

    @property
    def soft(self) -> int | None:
        """The soft limit this budget enforces — ``None`` when there is no
        one to ask, whatever the personas set."""
        return self.limits.soft if self.ask is not None else None

    def should_ask(self, calls_made: int) -> bool:
        """True when the call about to be made is the first one beyond the
        soft limit and the question has not been asked this answer."""
        soft = self.soft
        return soft is not None and not self.asked and calls_made >= soft

    async def ask_employee(self, calls_made: int) -> PauseOutcome:
        """Ask once (``asked`` is set first, so a failing ask is never
        retried) and record a Stop or a timeout in ``stopped``. A prompt that
        raises counts as no answer — the employee was never asked. A
        ``TurnPausedError`` is not a failure of the prompt: the turn pauses,
        so it propagates."""
        assert self.ask is not None and self.limits.soft is not None
        self.asked = True
        try:
            answer = await self.ask(calls_made, self.limits.soft, self.limits.hard)
        except TurnPausedError:
            raise
        except Exception:
            logger.warning(
                "The soft tool-call limit prompt failed; counting it as Stop", exc_info=True
            )
            answer = None
        outcome: PauseOutcome = (
            "continue" if answer is True else "stop" if answer is False else "timeout"
        )
        if outcome != "continue":
            self.stopped = outcome
        return outcome
