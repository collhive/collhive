"""FrameRouter in detached mode: a chat turn frame goes to the turn
runner, a disconnect cancels nothing, and the runner-owned frames (stop, watch,
unwatch, pause replies) reach their handlers."""

import asyncio

import pytest
from fastapi import WebSocketDisconnect

from backend.api.ws_router import FrameRouter


class FakeWebSocket:
    def __init__(self, frames: list[dict | Exception]) -> None:
        self._frames = list(frames)
        self.sent: list[dict] = []

    async def receive_json(self) -> dict:
        if not self._frames:
            raise WebSocketDisconnect(code=1000)
        item = self._frames.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass


@pytest.mark.asyncio
async def test_a_turn_frame_is_started_on_the_runner_and_a_disconnect_cancels_nothing():
    started: list[dict] = []
    never_run = asyncio.Event()

    async def turn_handler(_data: dict) -> None:
        never_run.set()

    ws = FakeWebSocket([{"message": "hi", "conversation_id": "c1"}])
    router = FrameRouter(ws, turn_handler, start_turn=started.append)
    with pytest.raises(WebSocketDisconnect):
        await router.run()
    router.close()
    # The frame went to the runner; the router created no task of its own.
    assert started == [{"message": "hi", "conversation_id": "c1"}]
    assert router._active_turn is None and not never_run.is_set()


@pytest.mark.asyncio
async def test_a_second_turn_frame_is_not_dropped_by_the_router_in_detached_mode():
    started: list[dict] = []
    ws = FakeWebSocket([{"message": "a"}, {"type": "message", "message": "b"}])
    router = FrameRouter(ws, lambda d: asyncio.sleep(0), start_turn=started.append)
    with pytest.raises(WebSocketDisconnect):
        await router.run()
    # One turn at a time per conversation is the runner's rule, not the router's.
    assert [d["message"] for d in started] == ["a", "b"]


@pytest.mark.asyncio
async def test_runner_owned_frames_go_to_their_handlers():
    seen: list[tuple[str, str]] = []

    def handler(kind: str):
        async def _h(data: dict) -> None:
            seen.append((kind, data["conversation_id"]))
            if kind == "stop":
                raise RuntimeError("a failing handler never closes the socket")

        return _h

    ws = FakeWebSocket(
        [
            {"type": "watch", "conversation_id": "c1"},
            {"type": "stop", "conversation_id": "c1"},
            {"type": "unwatch", "conversation_id": "c2"},
        ]
    )
    router = FrameRouter(ws, lambda d: asyncio.sleep(0), start_turn=lambda d: None)
    router.frame_handlers = {k: handler(k) for k in ("watch", "stop", "unwatch")}
    with pytest.raises(WebSocketDisconnect):
        await router.run()
    assert seen == [("watch", "c1"), ("stop", "c1"), ("unwatch", "c2")]


@pytest.mark.asyncio
async def test_a_reply_frame_goes_to_the_reply_hook_first():
    taken: list[dict] = []
    ws = FakeWebSocket(
        [
            {"type": "tool_limit_reply", "request_id": "r1", "continue": True},
            {"type": "tool_limit_reply", "request_id": "r2", "continue": False},
        ]
    )
    router = FrameRouter(ws, lambda d: asyncio.sleep(0), start_turn=lambda d: None)
    fut = router.pending_replies.register("r2")

    async def hook(data: dict) -> bool:
        taken.append(data)
        return data["request_id"] == "r1"  # the runner knows r1 only

    router.reply_hook = hook
    with pytest.raises(WebSocketDisconnect):
        await router.run()
    # r1 was taken by the runner; r2 fell through to this connection's own registry.
    assert [d["request_id"] for d in taken] == ["r1", "r2"]
    assert fut.done() and fut.result()["request_id"] == "r2"
