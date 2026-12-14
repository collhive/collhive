"""Compacting old tool results inside one answer.

Inside one answer the tool loop re-sends every earlier tool call and result on
each round, so a long loop fills the model's context. Before each model request
of the loop, ``ToolLoopCompactor`` estimates the context with the context estimate
(characters over the chars-per-token ratio; the fixed part - instructions and
tool schemas - plus every message). Past ``TOOL_LOOP_COMPACT_CONTEXT_SHARE`` of
the CALLED model's context window it replaces eligible tool results with a short
stub, oldest first, until the estimate is back under. No extra model call, and
no recorded window means no compaction.

A stub points at ``read_more``: the full result is kept in the answer's
``ToolResultCap`` (the memory behind cut results), under the same id the
model already knows when the result was cut, so the model can read it again
without running the tool again. A result is eligible only if all of this holds:

- the model has answered it: a later model response exists, so the current
  round's results never are;
- it is not one of the ``TOOL_LOOP_COMPACT_KEEP_NEWEST`` newest results;
- the cap recorded it (``note_sent`` / ``note_replayed``) and can keep its full
  text readable for the rest of the answer - a result whose cut text was already
  dropped from memory is left as it is;
- it did not come with an image (the tool's images ride in the same request and
  cannot be re-read, so that result stays whole);
- it is not an ``ask_user`` answer (the employee's choice), and the stub would
  be shorter than the result.

The hook is pydantic-ai's ``ProcessHistory`` capability (``before_model_request``
with the run's ``RunContext``): it sees the model actually called, runs before
EVERY request of the loop, and writes what it returns back to the run's own
messages, so a stub stays a stub on the following rounds. (``history_processors=``
was removed from ``Agent`` in pydantic-ai 2.) The stubs live only in those
messages: the answer's records (``calls``, the trace, the stored resume state)
keep every full result.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolReturnPart,
    UserPromptPart,
)

from backend.agents._history import (
    estimate_tokens,
    has_attachments,
    input_text_chars,
    messages_chars,
)
from backend.agents.resume import turn_gathered
from backend.agents.tool_result_cap import ToolResultCap
from backend.constants import (
    CHARS_PER_TOKEN,
    READ_MORE_TOOL_NAME,
    TOOL_LOOP_COMPACT_CONTEXT_SHARE,
    TOOL_LOOP_COMPACT_KEEP_NEWEST,
)
from backend.db.constants import BuiltinTool, TraceEventType
from backend.providers.labels import model_label
from backend.telemetry.writer import write_trace_event

#: Tools whose results are never compacted: the employee's own choices.
NEVER_COMPACTED_TOOLS = frozenset({BuiltinTool.ASK_USER.value})

# Sized with the most digits an id can have, so the planner's estimate of a stub
# is never shorter than the real one.
_ID_PLACEHOLDER = "c99999"


def _kb(chars: int) -> str:
    return f"{chars / 1024:.1f} KB"


def compact_stub_text(tool: str, full_chars: int, call_id: str) -> str:
    """What the model reads in place of an old result: the tool, the size,
    that it was already read, and how to see it again. Never any of the
    result's text."""
    return (
        f"Output of `{tool}`, {_kb(full_chars)}, already read; "
        f"call read_more with call={call_id} to see it again."
    )


def _content_chars(content: Any) -> int:
    """Characters of a tool return's content as ``messages_chars`` counts it."""
    return input_text_chars(content if isinstance(content, str) else str(content))


@dataclasses.dataclass
class _Planned:
    tool_call_id: str
    message_index: int
    old_chars: int
    estimated_tokens: int


@dataclasses.dataclass
class _Plan:
    stubs: list[_Planned]
    threshold_tokens: int = 0


class ToolLoopCompactor:
    """One tool loop's compaction: the policy above, over the answer's
    ``ToolResultCap``. ``process`` is the ``ProcessHistory`` hook;
    ``would_compact`` answers, without changing anything, whether it would stub
    something on these messages (what offers ``read_more`` on the request that
    carries the first stub). ``fixed_chars`` - what the agent sends whatever
    the history (``agent_fixed_chars``) - is set once the agent exists."""

    def __init__(
        self,
        cap: ToolResultCap,
        *,
        ratio: float = float(CHARS_PER_TOKEN),
        fixed_chars: int = 0,
        audit_event_id: Any = None,
        seq_ref: list[int] | None = None,
        actor: str = "subagent",
        share: float = TOOL_LOOP_COMPACT_CONTEXT_SHARE,
        keep_newest: int = TOOL_LOOP_COMPACT_KEEP_NEWEST,
    ) -> None:
        self._cap = cap
        self.ratio = ratio
        self.fixed_chars = fixed_chars
        self._audit_event_id = audit_event_id
        self._seq_ref = seq_ref
        self._actor = actor
        self._share = share
        self._keep_newest = keep_newest
        #: How many results this answer has stubbed (each counted once).
        self.compacted = 0

    # -- the plan (pure) -----------------------------------------------------------

    def _plan(self, messages: Sequence[ModelMessage], model: Any) -> _Plan:
        window = model_label(model).context_window
        if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
            return _Plan([])
        threshold = int(window * self._share)
        total_chars = self.fixed_chars + messages_chars(messages)
        estimate = estimate_tokens(total_chars, self.ratio)
        if estimate <= threshold:
            return _Plan([], threshold)

        returns: list[tuple[int, ToolReturnPart]] = []
        last_response = -1
        with_images: set[int] = set()
        for index, message in enumerate(messages):
            if isinstance(message, ModelResponse):
                last_response = index
            elif isinstance(message, ModelRequest):
                for part in message.parts:
                    if isinstance(part, ToolReturnPart):
                        returns.append((index, part))
                    elif isinstance(part, UserPromptPart) and has_attachments(part.content):
                        with_images.add(index)
        # "The newest results" are real tool results: a `read_more` page is not one.
        real = [p for _, p in returns if p.tool_name != READ_MORE_TOOL_NAME]
        protected = (
            {p.tool_call_id for p in real[len(real) - self._keep_newest :]}
            if self._keep_newest > 0
            else set()
        )
        stubs: list[_Planned] = []
        for index, part in returns:
            if estimate <= threshold:
                break
            call_id = part.tool_call_id
            if index >= last_response or call_id in protected or index in with_images:
                continue
            entry = self._cap.sent(call_id)
            if entry is None or entry.tool in NEVER_COMPACTED_TOOLS:
                continue
            if entry.stub_text is not None and part.content == entry.stub_text:
                continue  # already a stub
            if not self._cap.can_stub(call_id):
                continue
            old_chars = _content_chars(part.content)
            stub_chars = len(
                compact_stub_text(entry.tool, self._cap.full_chars_of(call_id), _ID_PLACEHOLDER)
            )
            saved = old_chars - stub_chars
            if saved <= 0:
                continue
            stubs.append(_Planned(call_id, index, old_chars, estimate))
            total_chars -= saved
            estimate = estimate_tokens(total_chars, self.ratio)
        return _Plan(stubs, threshold)

    def would_compact(self, messages: Sequence[ModelMessage], model: Any) -> bool:
        """Whether ``process`` would stub something on *messages* for *model*."""
        return bool(self._plan(messages, model).stubs)

    # -- the hook ------------------------------------------------------------------

    async def process(
        self, ctx: RunContext[Any], messages: list[ModelMessage]
    ) -> list[ModelMessage]:
        """The ``ProcessHistory`` hook: *messages* with the planned results
        replaced by stubs (a new list; the given messages are not changed)."""
        plan = self._plan(messages, ctx.model)
        if not plan.stubs:
            return messages
        by_message: dict[int, dict[str, str]] = {}
        for planned in plan.stubs:
            stub = self._cap.stub(planned.tool_call_id)
            entry = self._cap.sent(planned.tool_call_id)
            if stub is None or entry is None:
                continue
            text = compact_stub_text(entry.tool, stub.full_chars, stub.call_id)
            entry.stub_text = text
            by_message.setdefault(planned.message_index, {})[planned.tool_call_id] = text
            self._announce(planned, entry.tool, stub.call_id, stub.full_chars, len(text), plan)
        if not by_message:
            return messages
        out = list(messages)
        for index, texts in by_message.items():
            message = out[index]
            assert isinstance(message, ModelRequest)
            out[index] = dataclasses.replace(
                message,
                parts=[
                    dataclasses.replace(part, content=texts[part.tool_call_id])
                    if isinstance(part, ToolReturnPart) and part.tool_call_id in texts
                    else part
                    for part in message.parts
                ],
            )
        return out

    __call__ = process

    def _announce(
        self,
        planned: _Planned,
        tool: str,
        call_id: str,
        full_chars: int,
        stub_chars: int,
        plan: _Plan,
    ) -> None:
        """Mark the turn and write the trace row for one stubbed result. A result
        is planned once: once stubbed, its content is the stub and it is skipped."""
        record = turn_gathered.get()
        if record is not None:
            record.tool_results_compacted = True
        self.compacted += 1
        if self._audit_event_id is None or self._seq_ref is None:
            return
        write_trace_event(
            self._audit_event_id,
            self._seq_ref[0],
            TraceEventType.TOOL_RESULT_COMPACTED,
            self._actor,
            {
                "tool": tool,
                "tool_call_id": planned.tool_call_id,
                "call": call_id,
                "full_chars": full_chars,
                "sent_chars": planned.old_chars,
                "stub_chars": stub_chars,
                "estimated_tokens": planned.estimated_tokens,
                "threshold_tokens": plan.threshold_tokens,
            },
        )
        self._seq_ref[0] += 1
