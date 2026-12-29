"""Per-turn context for execution-environment tools.

Pure (no database, no I/O). Two ``ContextVar``s, set where a turn or an
automation step starts — like ``backend.telemetry.writer._local_dispatch_cb``
— and read by the tool dispatch (``backend/environments/dispatch.py``):

- ``turn_session_owner``: whose sessions the turn's environment tools use —
  the chat turn's conversation (``backend/api/chat.py``), or the automation
  run (``backend/automations/runner.py::_execute_ai_step``). Unset (None),
  an environment tool is refused with a clear tool error, never a crash.
  A nested ``consult_persona`` run inherits it: one conversation, one
  session per environment.
- ``turn_output_collector``: collects the files the turn's (or
  the automation step's) environment tool calls deliver out of
  ``/work/out``; the owner of the turn persists them with the reply (chat)
  or the run's output (automation). None: nothing is collected.
- ``environment_status_cb``: the turn's frame sender (chat only) — the
  dispatch sends ``environment_status`` frames through it while a session
  starts. None outside a chat turn: nothing is sent.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import UUID

from backend.constants import (
    ENVIRONMENT_OUTPUT_MAX_FILES,
    ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES,
    LIVE_VIEW_FRAME_FILES_MAX,
)


@dataclass(frozen=True)
class SessionOwner:
    """Whom a session belongs to: a conversation, or one automation run —
    exactly one of the two (``environment_sessions``' CHECK mirrors it)."""

    conversation_id: UUID | None = None
    automation_run_id: UUID | None = None

    def __post_init__(self) -> None:
        if (self.conversation_id is None) == (self.automation_run_id is None):
            raise ValueError("a session owner is a conversation or an automation run, not both")

    def label(self) -> str:
        if self.conversation_id is not None:
            return f"conversation:{self.conversation_id}"
        return f"automation_run:{self.automation_run_id}"


turn_session_owner: ContextVar[SessionOwner | None] = ContextVar("turn_session_owner", default=None)

#: ``async (frame: dict) -> None`` — the frame gets the turn's ``turn_id``
#: from the sender (``backend/api/chat.py``'s ``_turn_send``).
environment_status_cb: ContextVar[Callable[[dict], Awaitable[None]] | None] = ContextVar(
    "environment_status_cb", default=None
)


#: Set by a chat turn to a one-item list ``[False]``: the dispatch sets it to ``[True]`` when the
#: turn is stopped while a call ran in a sandbox that has background processes (the runner
#: restarts them), so the turn's closing frames and trace say so. ``None`` outside a chat turn.
turn_daemons_restarted: ContextVar[list[bool] | None] = ContextVar(
    "turn_daemons_restarted", default=None
)

#: Set by a chat turn to a function that says whether the turn was stopped by the employee (its
#: `stop_requested`). A cancellation is only the employee's Stop when it says so: a shutdown's
#: drain, or an automation's end, never is, and the runner is then never asked to restart the
#: sandbox's background processes. ``None`` outside a chat turn.
turn_stop_requested: ContextVar[Callable[[], bool] | None] = ContextVar(
    "turn_stop_requested", default=None
)

#: The session the environment tool call in progress ran in: set
#: by the dispatch once it has the session, read by the chokepoint when it
#: writes the call's ``audit_tool_call_steps`` row. Reset to None by the
#: chokepoint before each environment dispatch; each tool call runs in its own
#: task context, so concurrent calls never see each other's.
environment_call_session: ContextVar[UUID | None] = ContextVar(
    "environment_call_session", default=None
)


@dataclass(frozen=True)
class DeliveredFile:
    """One file taken out of a sandbox's ``/work/out`` for delivery: its
    name, the media type sniffed from its BYTES, and the bytes."""

    name: str
    media_type: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class SecretItem:
    """A secret a built-in handler minted for the employee: shown once in
    the reveal box under the turn's answer, never to the model. ``value`` is the secret and
    leaves this object only into the sealed ``messages.secret_items`` column (it is kept out
    of ``repr`` so a log line or a failed assertion cannot print it). ``label`` and the
    optional ``url`` / ``auth_mode`` / ``signature_header`` are what the box shows beside it
    and are not secret."""

    id: UUID
    label: str
    value: str = field(repr=False)
    url: str | None = None
    auth_mode: str | None = None
    signature_header: str | None = None


@dataclass
class OutputCollector:
    """What one turn (or one automation step) has delivered so far, with the
    bounds it may still take: at most ``ENVIRONMENT_OUTPUT_MAX_FILES`` files
    and ``ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES`` bytes in total (each file is
    also held to ``ENVIRONMENT_FILE_MAX_BYTES`` by the runner and the
    dispatch)."""

    files: list[DeliveredFile] = field(default_factory=list)
    # Files an earlier attempt of this turn delivered before the
    # turn paused. They are already stored (pending attachments, encrypted);
    # the attempt that writes the reply adopts them. Their count and size
    # still weigh on this turn's bounds. ``(attachment id, size)`` in delivery
    # order.
    carried: list[tuple[UUID, int]] = field(default_factory=list)
    # (name, size, mtime) of files already taken or already reported as
    # skipped, so a file that could not be moved out of /work/out is not
    # delivered twice and a skipped one is reported once.
    seen: set[tuple[str, int, int]] = field(default_factory=set)
    # Set by a built-in skill tool that wrote the caller's
    # personal skills: the chat client refetches its Skills lists on the turn's
    # closing frame.
    skills_changed: bool = False
    # The next-prompt suggestion the turn's last
    # ``suggest_next_prompt`` call set (the last call wins). It rides the
    # closing ``response`` frame and is stored encrypted with the answer.
    suggested_prompt: str | None = None
    # The ``{kind, request}`` the turn's last ``suggest_save_as`` call set (the
    # last call wins). Rides the closing ``response`` frame, stored encrypted with the answer.
    save_as_suggestion: dict[str, str] | None = None

    # The last frames of live views kept with the answer (they are in ``files`` too, so they are
    # stored like any delivered file, but they have an allowance of their own: they do not use up
    # the files and bytes a tool may send, and are not used up by them).
    live_frames: int = 0
    live_bytes: int = 0

    def keep_live_frame(self, frame: DeliveredFile) -> bool:
        """Keep a call's last frame with the answer; False (nothing kept) past
        ``LIVE_VIEW_FRAME_FILES_MAX`` frames in one answer."""
        if self.live_frames >= LIVE_VIEW_FRAME_FILES_MAX:
            return False
        self.files.append(frame)
        self.live_frames += 1
        self.live_bytes += frame.size
        return True

    @property
    def total_bytes(self) -> int:
        return (
            sum(f.size for f in self.files)
            - self.live_bytes
            + sum(size for _id, size in self.carried)
        )

    def files_left(self) -> int:
        used = len(self.files) - self.live_frames + len(self.carried)
        return max(ENVIRONMENT_OUTPUT_MAX_FILES - used, 0)

    def bytes_left(self) -> int:
        return max(ENVIRONMENT_OUTPUT_MAX_TOTAL_BYTES - self.total_bytes, 0)


#: The turn's (or step's) collector; None outside one.
turn_output_collector: ContextVar[OutputCollector | None] = ContextVar(
    "turn_output_collector", default=None
)


@dataclass(frozen=True)
class RunFile:
    """A file a run step delivered, as stored with the run's output: the
    attachment row on the monitoring message, and its name."""

    attachment_id: UUID
    name: str


@dataclass
class RunOutputFiles:
    """The files an automation run's steps have delivered so far (issue
    they are attached to the run's output and to its
    chat deliveries). A chat delivery step attaches the files it has not
    attached yet (per delivery step), so a loop that delivers once per
    iteration does not repeat an earlier iteration's file."""

    files: list[RunFile] = field(default_factory=list)
    delivered: dict[UUID, set[UUID]] = field(default_factory=dict)
    # Files a step delivered and then FAILED on: kept (bytes) for the run's
    # next message, the monitoring error message, instead of being dropped.
    orphans: list[DeliveredFile] = field(default_factory=list)

    def take_orphans(self) -> list[DeliveredFile]:
        taken, self.orphans = self.orphans, []
        return taken

    def add(self, files: list[RunFile]) -> None:
        self.files.extend(files)

    def pending_for(self, delivery_step_id: UUID) -> list[RunFile]:
        done = self.delivered.get(delivery_step_id, set())
        return [f for f in self.files if f.attachment_id not in done]

    def mark_delivered(self, delivery_step_id: UUID, files: list[RunFile]) -> None:
        self.delivered.setdefault(delivery_step_id, set()).update(f.attachment_id for f in files)


#: The run's file registry; None outside an automation run.
run_output_files: ContextVar[RunOutputFiles | None] = ContextVar("run_output_files", default=None)


@contextmanager
def run_files(registry: RunOutputFiles | None) -> Iterator[None]:
    """Set ``run_output_files`` for the block."""
    token = run_output_files.set(registry)
    try:
        yield
    finally:
        run_output_files.reset(token)


@contextmanager
def output_collector(collector: OutputCollector | None) -> Iterator[None]:
    """Set ``turn_output_collector`` for the block."""
    token = turn_output_collector.set(collector)
    try:
        yield
    finally:
        turn_output_collector.reset(token)


@contextmanager
def session_owner(owner: SessionOwner | None) -> Iterator[None]:
    """Set ``turn_session_owner`` for the block."""
    token = turn_session_owner.set(owner)
    try:
        yield
    finally:
        turn_session_owner.reset(token)
