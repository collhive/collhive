"""The ``summarised`` frame: the thread's "Earlier messages were
summarised" line is a normal-view element, so the frame is sent whatever the
Detailed view setting - and carries no text, only whether this turn's prompt is
where the line goes."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from backend.api.chat import _send_trace_frame
from backend.db.constants import TraceEventType


class _Socket:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.frames.append(data)


PAYLOAD = {
    "call": "persona_run",
    "scope": "conversation",
    "from_sequence": 1,
    "through_sequence": 40,
    "messages_summarised": 40,
    "first": True,
    "marker_sequence": 41,
    "model": "A model name",
    "summary_tokens_after": 900,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("detailed", [False, True])
async def test_the_frame_is_sent_with_or_without_the_detailed_view(detailed):
    socket = _Socket()
    await _send_trace_frame(
        socket,  # type: ignore[arg-type]
        detailed,
        TraceEventType.CONVERSATION_SUMMARISED,
        3,
        "subagent",
        PAYLOAD,
        turn_id="turn-1",
    )
    frames = [f for f in socket.frames if f["type"] == "summarised"]
    assert frames == [{"type": "summarised", "first": True, "turn_id": "turn-1"}]
    if not detailed:
        # Under locked_off nothing else about the event reaches the wire.
        assert len(socket.frames) == 1
        assert "A model name" not in str(socket.frames)


@pytest.mark.asyncio
async def test_a_later_update_says_it_is_not_first():
    socket = _Socket()
    await _send_trace_frame(
        socket,  # type: ignore[arg-type]
        False,
        TraceEventType.CONVERSATION_SUMMARISED,
        3,
        "subagent",
        {**PAYLOAD, "first": False},
    )
    assert socket.frames == [{"type": "summarised", "first": False}]


@pytest.mark.asyncio
async def test_a_failed_update_sends_no_frame_when_the_detailed_view_is_off():
    socket = _Socket()
    await _send_trace_frame(
        socket,  # type: ignore[arg-type]
        False,
        TraceEventType.CONVERSATION_SUMMARY_FAILED,
        3,
        "subagent",
        {"reason": "model_error"},
    )
    assert socket.frames == []


@pytest.mark.asyncio
async def test_trace_event_frame_carries_the_events_own_instant():
    """The `trace_event` frame names the stored row's instant."""
    socket = _Socket()
    when = datetime(2026, 11, 12, 14, 7, 32, 500000, tzinfo=UTC)
    await _send_trace_frame(
        socket,  # type: ignore[arg-type]
        True,
        TraceEventType.TOOL_CALLED,
        4,
        "subagent",
        {"tool": "t"},
        when,
        turn_id="turn-1",
    )
    [frame] = [f for f in socket.frames if f["type"] == "trace_event"]
    assert datetime.fromisoformat(frame["ts"]) == when


@pytest.mark.asyncio
async def test_trace_event_frame_without_an_instant_has_no_ts():
    socket = _Socket()
    await _send_trace_frame(
        socket,  # type: ignore[arg-type]
        True,
        TraceEventType.TOOL_CALLED,
        4,
        "subagent",
        {"tool": "t"},
    )
    [frame] = [f for f in socket.frames if f["type"] == "trace_event"]
    assert "ts" not in frame
