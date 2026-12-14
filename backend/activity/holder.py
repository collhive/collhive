"""Whose work holds a database connection or runs a call.

A ``ContextVar`` carries the ``Holder`` of the code currently running: a chat
turn, an automation run, an HTTP/WebSocket request, or - when nothing sets one -
the system (a heartbeat, a reaper, the scheduler), labelled with the asyncio
task's name. The pool events and the in-flight registry read it at checkout /
call start. A holder has no content of any kind.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID


class HolderKind(StrEnum):
    TURN = "turn"
    AUTOMATION_RUN = "automation_run"
    REQUEST = "request"
    SYSTEM = "system"


UNMATCHED = "unmatched"
UNNAMED_TASK = "unnamed task"
_DEFAULT_TASK_NAME = re.compile(r"Task-\d+")


@dataclass(frozen=True)
class Holder:
    kind: HolderKind
    user_id: UUID | None = None
    conversation_id: UUID | None = None
    # The prompt message id the turn runner keys on.
    turn_id: UUID | None = None
    run_id: UUID | None = None
    # request: "<METHOD> <route template>"; system: the asyncio task name.
    label: str = ""
    # A request's ASGI scope: the route is matched after the middleware ran, so
    # the template is read from it when the holder is resolved (checkout / call
    # start). Never serialised.
    scope: Mapping[str, Any] | None = field(default=None, compare=False, repr=False)

    def resolved(self) -> Holder:
        """This holder with a request's route template filled in."""
        if self.scope is None:
            return self
        label = request_label(self.scope)
        return dataclasses.replace(self, label=label, scope=None)


def request_label(scope: Mapping[str, Any]) -> str:
    """``GET /api/conversations/{conversation_id}`` - the method and the route
    TEMPLATE (never the raw path, whose ids would land in the label), or the
    method plus ``unmatched`` when no route matched."""
    method = "WS" if scope.get("type") == "websocket" else str(scope.get("method", "?"))
    route = scope.get("route")
    template = getattr(route, "path", None)
    return f"{method} {template if isinstance(template, str) and template else UNMATCHED}"


_current: ContextVar[Holder | None] = ContextVar("collhive_activity_holder", default=None)


def _task_name() -> str:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return "unknown"
    if task is None:
        return "unknown"
    name = task.get_name()
    # asyncio's default "Task-<n>" differs per task and says nothing: label every
    # one alike so they group in the Activity view.
    return UNNAMED_TASK if _DEFAULT_TASK_NAME.fullmatch(name) else name


def current_holder() -> Holder:
    """The holder of the running code, resolved now. Unset means system."""
    holder = _current.get()
    if holder is None:
        return Holder(kind=HolderKind.SYSTEM, label=_task_name())
    return holder.resolved()


@contextlib.contextmanager
def holder_scope(holder: Holder) -> Iterator[None]:
    """Run the block as *holder*; the previous holder comes back after it."""
    token = _current.set(holder)
    try:
        yield
    finally:
        _current.reset(token)


def update_turn_holder(**changes: Any) -> None:
    """Fill in what a turn learns while it runs (its conversation, its prompt):
    only when the running code IS a turn - a no-op anywhere else."""
    holder = _current.get()
    if holder is not None and holder.kind == HolderKind.TURN:
        _current.set(dataclasses.replace(holder, **changes))
