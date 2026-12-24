"""Chained personas: what a later step of one chat turn is given.

A turn can be answered by several of the conversation's personas in turn (``Supervisor``,
``chat_max_personas_per_turn``): after each answer the router decides whether another persona
is needed. Each persona runs as its own ``PersonaSubagent`` with its own tools, permissions and
tool-call budget; what it receives of the steps before it is built here - the earlier answers
as context, and one short instruction in place of repeating the employee's request.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

from backend.agents._history import LoadedHistory
from backend.constants import CHAIN_ROUTER_ANSWER_MAX_CHARS
from backend.services.chain_steps import ChainAnswer

# The request a later persona's run reads. The earlier answers precede it in the history, the
# employee's own request before them.
CHAIN_STEP_PROMPT = (
    "The request above has already been answered in part by {names}. Answer the rest of it:"
    " the part that your role and tools cover. Do not repeat what they wrote, and do not"
    " address them; write to the employee."
)

# Each earlier answer in the history is headed by the persona that wrote it.
_ANSWER_HEADING = "[{name}]"
_UNNAMED_PERSONA = "another persona"


# What the audit row of a step the router ended says.
CHAIN_DONE_SUMMARY = "No further persona was needed."


@dataclass
class ChainRun:
    """The chain a ``Supervisor`` run is a step of.

    ``step`` is 0 for the first persona and 1, 2, ... for the next; ``cap`` is the admin's
    most personas per turn; ``answers`` are the finished steps before this one;
    ``forced_persona_id`` is the persona a failed step had routed to, run again by a Retry
    (when it is still reachable; else the router decides again). ``fresh`` is a step the
    router opened just now (not a Retry, Continue or resumed attempt of one): the chat-policy
    guard already screened the request at the first step. ``picked_persona_id`` is filled by
    the Supervisor once the step's persona is known, for the step's own writers to read.
    ``closing``: the prompt has a stored later step; if the turn can no longer be chained (the
    persona was deselected, the cap is 1), the step is closed, not answered again."""

    step: int = 0
    cap: int = 1
    answers: Sequence[ChainAnswer] = field(default_factory=tuple)
    forced_persona_id: UUID | None = None
    fresh: bool = False
    closing: bool = False
    picked_persona_id: UUID | None = None

    @property
    def used_persona_ids(self) -> frozenset[UUID]:
        return frozenset(a.persona_id for a in self.answers if a.persona_id is not None)


def _name(answer: ChainAnswer) -> str:
    return answer.persona_name or _UNNAMED_PERSONA


def step_prompt(answers: Sequence[ChainAnswer]) -> str:
    """The instruction a later step's persona is given in place of the request."""
    names = [_name(a) for a in answers]
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return CHAIN_STEP_PROMPT.format(names=joined)


def step_history(
    history: Sequence[dict] | None,
    request: str,
    answers: Sequence[ChainAnswer],
    *,
    prompt_sequence: int,
) -> LoadedHistory:
    """The history a later step's run reads: the conversation's own, the employee's request,
    then the earlier steps' answers as ONE assistant message, each under its persona's name.

    The result is a ``LoadedHistory`` carrying the original's fitting metadata (the rolling
    summary and the sizes), with the two new messages at their stored sequences."""
    items = list(history or [])
    sequences = list(getattr(history, "sequences", None) or [])
    keeps_sequences = len(sequences) == len(items)
    out = LoadedHistory(items, sequences if keeps_sequences else None)
    for name in ("chars_per_token", "ratio_measured", "older_max_sequence", "summary"):
        if hasattr(history, name):
            setattr(out, name, getattr(history, name))
    out.skipped_unreadable = list(getattr(history, "skipped_unreadable", None) or [])
    out.append({"role": "user", "content": request})
    out.append(
        {
            "role": "assistant",
            "content": "\n\n".join(
                f"{_ANSWER_HEADING.format(name=_name(a))}\n{a.text}" for a in answers
            ),
        }
    )
    if keeps_sequences:
        out.sequences.extend([prompt_sequence, max((a.sequence for a in answers), default=0)])
    return out


def router_digest(answers: Sequence[ChainAnswer]) -> str:
    """The earlier answers as the router reads them: each cut to
    ``CHAIN_ROUTER_ANSWER_MAX_CHARS`` (its start and its end are kept)."""
    parts: list[str] = []
    for a in answers:
        text = a.text
        if len(text) > CHAIN_ROUTER_ANSWER_MAX_CHARS:
            half = CHAIN_ROUTER_ANSWER_MAX_CHARS // 2
            text = f"{text[:half]}\n[…]\n{text[-half:]}"
        parts.append(f"{_ANSWER_HEADING.format(name=_name(a))}\n{text}")
    return "\n\n".join(parts)
