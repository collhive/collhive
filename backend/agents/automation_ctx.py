"""Autonomy-ceiling contextvar for automation runs.

The ceiling is a per-turn (per-asyncio-task) contextvar that the runner
sets before calling ``Supervisor.run``.  The infra gate in
``backend/agents/groups/base.py`` reads it to enforce the ceiling without any
prompt-level instruction.

Usage (the runner — NOT this file):

    from backend.agents.automation_ctx import automation_ceiling_ctx, ceiling_context

    # Context-manager style (auto-resets on exit):
    async with ceiling_context("read_only"):
        result = await supervisor.run(...)

    # Or manual token style:
    token = automation_ceiling_ctx.set("read_only")
    try:
        result = await supervisor.run(...)
    finally:
        automation_ceiling_ctx.reset(token)

Design:
  - None  → not an automation run; no ceiling applied (normal interactive turn).
  - "read_only" → the ceiling every admin block carries (``MaxAutonomy.READ_ONLY``).
  - "unrestricted" → set only for a personal-skill step of an employee's own
    automation: chat's write rules, narrowed by the security
    profile and the per-call gate; the gate acts on "read_only" only.
    Future ceilings (e.g. "confirmed_write") can be added here and in the gate
    without changing the contextvar shape.

The contextvar is intentionally NOT imported by ``supervisor.py`` — the gate is
in ``base.py`` (subagent dispatch), which is the earliest safe enforcement point.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

# None = no automation ceiling active (normal interactive turn).
# str  = ceiling value, e.g. "read_only".
automation_ceiling_ctx: ContextVar[str | None] = ContextVar("automation_ceiling_ctx", default=None)


# True while a ``consult_persona`` nested run executes: the consulted persona
# answers the consulting persona, never the employee.
consult_nested_ctx: ContextVar[bool] = ContextVar("consult_nested_ctx", default=False)
# The prefix of the cut-result ids a nested consult run hands out,
# e.g. "k3." - so ids are unique within one audit event, where the consulting
# run's own ``c1`` and a nested run's would otherwise collide in the trace.
consult_cut_prefix_ctx: ContextVar[str] = ContextVar("consult_cut_prefix_ctx", default="")


@asynccontextmanager
async def ceiling_context(ceiling: str) -> AsyncGenerator[None]:
    """Async context manager that sets ``automation_ceiling_ctx`` for the duration.

    Resets the contextvar to its previous value on exit (error or normal), so
    nested calls preserve the outer ceiling correctly.

    Args:
        ceiling: The ceiling value to set (e.g. ``"read_only"``).
    """
    token = automation_ceiling_ctx.set(ceiling)
    try:
        yield
    finally:
        automation_ceiling_ctx.reset(token)


@dataclass(frozen=True)
class AutomationStepScope:
    """The unattended step an automation run is executing: its id and
    the tools its owner pre-approved for it, as ``(mcp_server_id, mcp_tool)``. A
    tool that asks before running (its own setting or the workspace default) runs
    in such a step only if it is in ``approved``; otherwise the call is refused.
    ``None`` outside an automation step."""

    step_id: UUID
    approved: frozenset[tuple[UUID, str]] = frozenset()


automation_step_ctx: ContextVar[AutomationStepScope | None] = ContextVar(
    "automation_step_ctx", default=None
)
