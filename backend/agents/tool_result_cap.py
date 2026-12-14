"""Capping what a tool result sends the model, and `read_more`.

Every tool result of a tool loop — environment, MCP, built-in, a consulted
persona's answer — goes back to the model on each following round. A result
longer than the limit of the model making the call
(``backend.providers.tool_result_limit``) is cut here, to a version the model
is sent; the full result stays in the trace and, for the rest of the answer, in
memory (``ToolResultCap``), where the ``read_more`` tool pages through it
without dispatching the original call again.

How a result is cut (deterministic, no model involved):

- **Text** (a string result): about the first two-thirds and the last third of
  the limit, a marker in the middle.
- **Structured** (a dict or list, e.g. an MCP result or an exec's
  ``{stdout, stderr, ...}``): every long string value is shortened the same
  way, and a long list or dict keeps its first items and ends with a
  "N more items" entry, so the value stays valid JSON and its serialized form
  fits the limit. Should nothing structural fit (a huge number of small keys),
  the serialized form is cut as text instead.

The limit counts CHARACTERS (``backend.constants``'s ``CHARS_PER_TOKEN``
comment says why). Images never pass through here: the caller cuts only the
binary-free form of a result (``tool_result_without_binary``) and attaches the
images separately.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from backend.builtin_tools.read_more import READ_MORE_DESCRIPTION, READ_MORE_SCHEMA
from backend.constants import (
    READ_MORE_MAX_STORED_RESULTS,
    READ_MORE_TOOL_NAME,
    TOOL_RESULT_HEAD_SHARE,
)
from backend.providers.labels import model_label
from backend.providers.tool_result_limit import resolve_tool_result_limit

# The smallest string cap the structured cut tries before it gives up on
# keeping the value structured.
_MIN_STRING_CAP = 16
# How many items a list/dict keeps, per character of the string cap.
_CHARS_PER_ITEM = 64
_MAX_DEPTH = 40
_MAX_ATTEMPTS = 60

# What a page of `read_more` carries around the slice (kept short and bounded).
_PAGE_HEADER = "[chars {start}-{end} of {total} of call {call}]"
_PAGE_NEXT = " Next: call read_more with call={call}, from={end}."
_PAGE_DONE = " End of the result."


def tool_result_limit_of(model: Any) -> int:
    """The characters of one tool result sent to *model* — the limit its
    registry tag carries; the automatic no-window value for a model the
    registry did not build."""
    return resolve_tool_result_limit(None, model_label(model).tool_result_chars)


def result_text(value: Any) -> str:
    """The text form of a result: itself for a string, else compact JSON
    (unicode kept, anything unserialisable as its ``str``)."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _kb(chars: int) -> str:
    return f"{chars / 1024:.1f} KB"


def _marker(cut_chars: int, call_id: str) -> str:
    return f"…[{_kb(cut_chars)} cut — call read_more with call={call_id} to see the rest]…"


_HINT_IN_MARKER = re.compile(r" — call read_more with call=[\w.]+ to see the rest\]")
_HINT_IN_COUNT = re.compile(r" \(call read_more with call=[\w.]+\)")


def without_read_more_hints(text: str) -> str:
    """*text* with the "call read_more" hints removed from its cut markers,
    for a prompt whose model has no tools (a tools-free summary): the marker
    then reads ``…[N KB cut]…`` and offers nothing the model cannot do."""
    return _HINT_IN_COUNT.sub("", _HINT_IN_MARKER.sub("]", text))


def shorten_text(text: str, cap: int, call_id: str) -> str:
    """*text* if it fits *cap* characters, else its start and end around a
    cut marker, the whole at most *cap* characters long (the marker alone when
    *cap* is smaller than it)."""
    if len(text) <= cap:
        return text
    # Sized with the most digits the marker can have, so the real one never
    # makes the result longer than `cap`.
    keep = max(cap - len(_marker(len(text), call_id)), 0)
    head_num, head_den = TOOL_RESULT_HEAD_SHARE
    head = keep * head_num // head_den
    tail = keep - head
    cut = len(text) - head - tail
    return text[:head] + _marker(cut, call_id) + (text[len(text) - tail :] if tail else "")


def _trim(value: Any, string_cap: int, items: int, call_id: str, depth: int = 0) -> Any:
    if isinstance(value, str):
        return shorten_text(value, string_cap, call_id)
    if depth >= _MAX_DEPTH:
        return shorten_text(result_text(value), string_cap, call_id)
    if isinstance(value, (list, tuple)):
        kept = [_trim(v, string_cap, items, call_id, depth + 1) for v in value[:items]]
        if len(value) > items:
            kept.append(f"… {len(value) - items} more items (call read_more with call={call_id})")
        return kept
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= items:
                out["…"] = f"{len(value) - items} more fields (call read_more with call={call_id})"
                break
            out[k] = _trim(v, string_cap, items, call_id, depth + 1)
        return out
    return value


def shorten_structured(value: Any, limit: int, call_id: str) -> Any:
    """*value* trimmed field by field until its compact JSON fits *limit*
    characters; the trimmed value, or — when no trimming keeps it structured
    and within the limit — its serialized form cut as text.

    Two knobs shrink together, deterministically: how long a string may stay
    and how many items a list or dict keeps. The string cap drops first (in
    proportion to the overshoot, at least 10% a round); the item count follows
    it down and, once the strings are as short as they go, keeps shrinking on
    its own to a single item. Once something fits, the item count is grown
    back by binary search to the most items that still fit."""
    string_cap = limit
    items = max(1, string_cap // _CHARS_PER_ITEM)
    for _ in range(_MAX_ATTEMPTS):
        trimmed = _trim(value, string_cap, items, call_id)
        size = len(result_text(trimmed))
        if size <= limit:
            return _grow_items(value, string_cap, items, trimmed, limit, call_id)
        if string_cap > _MIN_STRING_CAP:
            shrunk = min(int(string_cap * 0.9), int(string_cap * limit / size * 0.98))
            string_cap = max(shrunk, _MIN_STRING_CAP)
            items = max(1, min(items, string_cap // _CHARS_PER_ITEM))
        elif items > 1:
            items = items * 3 // 4
        else:
            break
    return shorten_text(result_text(value), limit, call_id)


def _longest_container(value: Any, depth: int = 0) -> int:
    """The length of the longest list or dict in *value* (the most items any
    item cap could keep)."""
    if depth >= _MAX_DEPTH:
        return 0
    if isinstance(value, (list, tuple)):
        children: Any = value
    elif isinstance(value, dict):
        children = value.values()
    else:
        return 0
    return max([len(value), *(_longest_container(v, depth + 1) for v in children)])


def _grow_items(
    value: Any, string_cap: int, items: int, fitting: Any, limit: int, call_id: str
) -> Any:
    """*fitting* (the value trimmed with *items* kept) grown to the most items
    that still fit *limit*: a binary search on the item count, so a limit
    carries as many items as it holds, not the few the first guess kept."""
    low, high = items, _longest_container(value)
    best = fitting
    while low < high:
        mid = (low + high + 1) // 2
        candidate = _trim(value, string_cap, mid, call_id)
        if len(result_text(candidate)) <= limit:
            low, best = mid, candidate
        else:
            high = mid - 1
    return best


@dataclass(frozen=True)
class CutInfo:
    """That a result was cut for the model, and by how much: what the trace
    row's marker shows (``sent to the model cut to N KB of M KB``)."""

    call_id: str
    sent_chars: int
    full_chars: int

    def payload(self) -> dict[str, Any]:
        """The trace-row form. Sizes only — never any text."""
        return {
            "call": self.call_id,
            "sent_chars": self.sent_chars,
            "full_chars": self.full_chars,
        }


@dataclass(frozen=True)
class CapOutcome:
    """One result run through the cap: the value the model is sent (the
    input unchanged when it fit) and, when cut, what was done."""

    value: Any
    cut: CutInfo | None = None


@dataclass
class StoredResult:
    """A cut result's full text, kept for ``read_more``. ``redacted`` — the
    original call's records hold a redacted form of it (a built-in tool's
    ``audit_result``): a page of it is recorded by size only."""

    text: str
    redacted: bool


@dataclass
class SentResult:
    """One tool result the model was sent, as the answer's memory knows it
    enough to replace it with a stub later and keep the full
     result readable. ``cut_id`` - the ``read_more`` id of its stored full text
     when it was cut; else ``value`` is what was sent, which IS the full result.
     ``stub_id`` / ``stub_text`` are set once it has been stubbed."""

    tool: str
    cut_id: str | None
    value: Any
    redacted: bool
    full_chars: int | None = None
    stub_id: str | None = None
    stub_text: str | None = None


@dataclass(frozen=True)
class Stub:
    """A result made readable for a stub: the ``read_more`` id that shows it
    again and the size of its full text."""

    call_id: str
    full_chars: int


class ReadMoreError(Exception):
    """A ``read_more`` request that cannot be answered; the message is what
    the model reads."""


class ToolResultCap:
    """One tool loop's record of the results it cut (the memory behind
    ``read_more``). One per ``PersonaSubagent._run``: never shared with a
    nested consult run, never outliving the answer."""

    def __init__(self, id_prefix: str = "") -> None:
        # A nested consult run's ids carry a prefix (``k3.c1``) so they never
        # collide with the consulting run's in one audit event.
        self._prefix = id_prefix
        self._stored: OrderedDict[str, StoredResult] = OrderedDict()
        self._seq = 0
        # Every result the model was sent, by the engine's call id;
        # and the stored results a stub points at, which are never dropped.
        self._sent: dict[str, SentResult] = {}
        self._pinned: set[str] = set()

    @property
    def has_cuts(self) -> bool:
        """Whether any result of this answer was cut or made readable for a
        stub — what offers ``read_more``."""
        return self._seq > 0

    def _evict(self) -> None:
        """Drop the oldest stored results beyond the bound. A result a stub
        points at is pinned: it is never dropped, so a stub always reads (the
        pinned ones are bounded by the answer's tool-call limit)."""
        loose = [k for k in self._stored if k not in self._pinned]
        for key in loose[: max(0, len(loose) - READ_MORE_MAX_STORED_RESULTS)]:
            del self._stored[key]

    def apply(self, value: Any, limit: int, *, redacted: bool = False) -> CapOutcome:
        """Cap *value* (already without binary blocks) to *limit* characters.
        A value that fits comes back as is; a longer one is cut and its full
        text stored under the next call id."""
        text = result_text(value)
        if len(text) <= limit:
            return CapOutcome(value)
        self._seq += 1
        call_id = f"{self._prefix}c{self._seq}"
        cut = (
            shorten_text(value, limit, call_id)
            if isinstance(value, str)
            else shorten_structured(value, limit, call_id)
        )
        self._stored[call_id] = StoredResult(text=text, redacted=redacted)
        self._evict()
        return CapOutcome(
            cut, CutInfo(call_id=call_id, sent_chars=len(result_text(cut)), full_chars=len(text))
        )

    # -- compaction -------------------------------------------------

    def note_sent(
        self, tool_call_id: str | None, tool: str, outcome: CapOutcome, *, redacted: bool = False
    ) -> None:
        """Record that the model was sent *outcome* for call *tool_call_id* of
        tool *tool*. Nothing is stored here: the full text is kept only if the
        result is later stubbed (a cut result's already is)."""
        if not tool_call_id:
            return
        cut = outcome.cut
        self._sent[tool_call_id] = SentResult(
            tool=tool,
            cut_id=cut.call_id if cut is not None else None,
            value=None if cut is not None else outcome.value,
            redacted=redacted,
            full_chars=cut.full_chars if cut is not None else None,
        )

    def note_replayed(
        self, tool_call_id: str, tool: str, value: Any, *, redacted: bool = False
    ) -> None:
        """Record a result a resumed run replays: *value* is
        what the model is sent for it, taken from the stored resume state
        (the capped version when it was cut - the full text is not kept
        across processes). *redacted*: the original call's records hold a
        redacted form of it (a built-in tool's ``audit_result``), so a page of
        it is recorded by size only."""
        self._sent[tool_call_id] = SentResult(
            tool=tool, cut_id=None, value=value, redacted=redacted
        )

    def sent(self, tool_call_id: str) -> SentResult | None:
        return self._sent.get(tool_call_id)

    def can_stub(self, tool_call_id: str) -> bool:
        """Whether the result of *tool_call_id* can be replaced by a stub that
        reads: it was sent, and its full text is (or can be) stored."""
        entry = self._sent.get(tool_call_id)
        if entry is None:
            return False
        if entry.stub_id is not None:
            return True
        return entry.cut_id is None or entry.cut_id in self._stored

    def full_chars_of(self, tool_call_id: str) -> int:
        """The size of the full text of a recorded result, in characters."""
        entry = self._sent[tool_call_id]
        if entry.full_chars is None:
            entry.full_chars = len(result_text(entry.value))
        return entry.full_chars

    def stub(self, tool_call_id: str) -> Stub | None:
        """Make the result of *tool_call_id* readable for a stub and pin it:
        the id of its cut when it was cut, else its full text is stored under
        the next id. ``None`` when it cannot be (see ``can_stub``). Idempotent."""
        entry = self._sent.get(tool_call_id)
        if entry is None:
            return None
        if entry.stub_id is not None:
            return Stub(entry.stub_id, self.full_chars_of(tool_call_id))
        if entry.cut_id is not None:
            if entry.cut_id not in self._stored:
                return None
            call_id = entry.cut_id
        else:
            text = result_text(entry.value)
            self._seq += 1
            call_id = f"{self._prefix}c{self._seq}"
            self._stored[call_id] = StoredResult(text=text, redacted=entry.redacted)
            entry.full_chars = len(text)
            entry.value = None  # the stored text is the record now
        self._pinned.add(call_id)
        entry.stub_id = call_id
        self._evict()
        return Stub(call_id, self.full_chars_of(tool_call_id))

    def _was_issued(self, call_id: str) -> bool:
        """Whether *call_id* is a cut id this answer handed out (and has
        since dropped)."""
        if not call_id.startswith(self._prefix + "c"):
            return False
        digits = call_id[len(self._prefix) + 1 :]
        return digits.isdigit() and 1 <= int(digits) <= self._seq

    def stored(self, call_id: str) -> StoredResult | None:
        return self._stored.get(call_id)

    def read(self, call_id: str, start: int, length: int | None, limit: int) -> str:
        """The page of call *call_id*'s full result from character *start*:
        a header, then at most *length* characters (default: as many as fit),
        the whole page at most *limit* characters. Raises ``ReadMoreError``
        for an unknown call or a start past the end."""
        stored = self._stored.get(call_id)
        if stored is None:
            if self._was_issued(call_id):
                raise ReadMoreError(
                    f"{call_id} is no longer kept (only the last "
                    f"{READ_MORE_MAX_STORED_RESULTS} cut results are)."
                )
            known = ", ".join(self._stored) or "none"
            raise ReadMoreError(
                f"There is no cut result {call_id!r} to read. Results that were cut: {known}."
            )
        total = len(stored.text)
        if start < 0:
            raise ReadMoreError("from must be 0 or more.")
        if start >= total:
            raise ReadMoreError(f"from={start} is past the end of call {call_id} ({total} chars).")
        # The header and footer, sized for the longest page this could be.
        overhead = (
            len(_PAGE_HEADER.format(start=start, end=total, total=total, call=call_id))
            + len(_PAGE_NEXT.format(call=call_id, end=total))
            + 2
        )
        room = max(limit - overhead, 1)
        take = room if length is None else max(1, min(length, room))
        end = min(start + take, total)
        header = _PAGE_HEADER.format(start=start, end=end, total=total, call=call_id)
        footer = _PAGE_DONE if end >= total else _PAGE_NEXT.format(call=call_id, end=end)
        return f"{header}\n{stored.text[start:end]}\n{footer.strip()}"


__all__ = [
    "READ_MORE_DESCRIPTION",
    "READ_MORE_SCHEMA",
    "READ_MORE_TOOL_NAME",
    "CapOutcome",
    "CutInfo",
    "ReadMoreError",
    "SentResult",
    "StoredResult",
    "Stub",
    "ToolResultCap",
    "result_text",
    "shorten_structured",
    "shorten_text",
    "tool_result_limit_of",
    "without_read_more_hints",
]
