"""Retry and Continue of a failed automation run.

The engine-side shapes of the feature, with no database dependency (the DB
half is ``backend.services._automations_run_state``):

- ``RunRecord`` — what a run gathers as it goes, in memory: the input that
  started it, the outputs of the top-level steps that finished, the writes it
  made (deliveries and mutating tool calls), and — when it fails — the
  exception and the failed AI step's tool calls (``ResumeState``).
  Nothing is persisted unless the run fails with a retryable code.
- ``StepRecord`` — one AI step's hand-off from ``_execute_ai_step``: the
  resume record its failure left and the writes it dispatched.
- ``RerunPlan`` — what a Retry or Continue starts a run with: the original
  input, and for Continue the finished steps' outputs plus the failed step's
  calls.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from backend.agents.resume import ResumeState

RERUN_RETRY = "retry"
RERUN_CONTINUE = "continue"

# Write labels a run records for its deliveries (a mutating tool's label is
# the engine's own "<tool> (<server>)").
DELIVERY_CHAT_WRITE_LABEL = "chat delivery"
DELIVERY_WEBHOOK_WRITE_LABEL = "webhook delivery"


class RerunRefusedError(Exception):
    """A Continue that cannot start any more: the
    graph was edited, or another persona would now run the failed step, between
    the plan and the run start. Raised before any step runs; ``code`` is one of
    ``rerun_graph_edited`` / ``rerun_persona_changed`` / ``rerun_not_allowed``."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


@dataclass
class StepRecord:
    """One AI step's hand-off out of ``_execute_ai_step``: filled by the step
    whether it succeeds or raises. ``resume`` is the resume record of its
    successful tool calls (``None`` when it made none), ``writes`` the
    mutating tools it dispatched, as ``"<tool> (<server>)"``."""

    resume: ResumeState | None = None
    writes: tuple[str, ...] = ()


@dataclass
class FailedStep:
    """The top-level AI step a run failed in, the exception, and what it
    gathered. ``exc`` is compared by identity with the run's own failure, so
    a loop body's absorbed failure is never taken for the run's."""

    step_id: UUID
    exc: BaseException
    record: StepRecord


@dataclass
class RunRecord:
    """What one run gathers for a possible Retry or Continue (module
    docstring). Mutated by the graph runner as the run goes."""

    # The trigger step that rooted the run, and the input the run was
    # started with (a webhook's ``extra_context``; ``None`` otherwise).
    trigger_step_id: UUID | None = None
    input_context: dict[str, Any] | None = None
    # Outputs of the top-level action / delivery / for_each steps that
    # finished, keyed by step id — JSON values; ``outputs_ok`` goes False when
    # one cannot be stored, and the run then offers no Continue.
    outputs: dict[str, Any] = field(default_factory=dict)
    outputs_ok: bool = True
    writes: list[str] = field(default_factory=list)
    failure: BaseException | None = None
    failed_step: FailedStep | None = None
    graph_fingerprint: str = ""
    # The files finished steps delivered out of /work/out, as the run's
    # registry holds them: (attachment id, name). A Continue re-registers them
    # so a later delivery still attaches them.
    files: list[tuple[UUID, str]] = field(default_factory=list)

    def record_output(self, step_id: UUID | str, value: Any) -> None:
        """Keep a finished top-level step's output for a Continue; a value
        that is not plain JSON turns Continue off for this run."""
        try:
            json.dumps(value)
        except (TypeError, ValueError):
            self.outputs_ok = False
            return
        self.outputs[str(step_id)] = value

    def add_writes(self, labels: Any) -> None:
        for label in labels:
            if label not in self.writes:
                self.writes.append(label)

    def failed_step_of_run(self) -> FailedStep | None:
        """The failed step, only when it is the exception the run died of."""
        step = self.failed_step
        if step is not None and step.exc is self.failure:
            return step
        return None


@dataclass(frozen=True)
class RerunPlan:
    """What a Retry or Continue starts its new run with, decided and loaded
    before the run starts (``backend.services.automation_run_actions``).

    ``extra_context`` is the original webhook input (``None`` for a scheduled
    or manual run); a Retry runs the graph as it is now with it. A Continue
    also carries ``replay_outputs`` (the finished steps' outputs, not run
    again) and ``resume_step_id`` + ``resume`` (the failed AI step and the
    calls it made, not dispatched again)."""

    kind: str
    source_run_id: UUID
    instance_id: UUID
    trigger: str
    trigger_step_id: UUID | None
    extra_context: dict[str, Any] | None = None
    replay_outputs: dict[str, Any] = field(default_factory=dict)
    resume_step_id: UUID | None = None
    resume: ResumeState | None = None
    # The writes the source run had made (Continue): carried on to the new run.
    prior_writes: tuple[str, ...] = ()
    # Continue only: the graph hash and the persona the plan was made under,
    # re-checked when the run starts (an edit in between refuses it), and the
    # files the finished steps delivered (re-registered, not re-created).
    graph_fingerprint: str = ""
    replay_files: tuple[tuple[UUID, str], ...] = ()
