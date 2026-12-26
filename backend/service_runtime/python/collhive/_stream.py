"""The live view of a call (context API v4): ``context.stream_frame`` and ``context.stream_text``.

The runner starts a channel for a call that may stream (the sandbox runner's ``stream_channel``):
a directory named by ``COLLHIVE_STREAM`` with a ``spool/`` and a FIFO ``bell``. This module writes
one record as a file of its own, then rings its name on the bell, so any number of threads and
processes never interleave. The limits come from the call's document (``stream``: max_fps,
max_frame_bytes, kinds, window), because a kept process cannot be told by its environment.

Best effort and never a failure of the tool: no channel, a limit passed, a full pipe, a dead relay
or a wrong argument all just drop the frame (the first drop is logged once). Frames are dropped
over the rate (the first of a second's worth passes, the rest wait for the next slot), over the
size, of a kind the tool may not send, or that are not JPEGs (the magic bytes).

The newest frame is never lost to a full spool: a frame that finds it full (or finds an older one
parked) is written whole aside and renamed to ``<dir>/slot/<id>`` (the "latest" slot, one frame at
most), then ``slot-<id>`` is rung and the slot files of a smaller sequence number are removed;
the relay takes it after the spool's files and at the end of the call, and skips a ring whose
file a newer frame replaced. Text is never parked. Threads calling ``stream_frame`` count as
several writers: no order is kept between them.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

# Mirrors of CollHive's constants (the shim imports nothing from CollHive); a unit test pins them.
TEXT_MAX_CHARS = 300
MAX_FPS_CEILING = 30
MAX_FRAME_BYTES_CEILING = 2 * 1024 * 1024
# What may wait in the spool before a writer adds nothing (the relay is behind, or the runner has
# paused it): this many frames' worth of bytes (of the call's own frame size), or this many
# records. So a slow relay never fills the sandbox's /tmp, and the tool never waits for it.
SPOOL_BACKLOG_FRAMES = 4
SPOOL_BACKLOG_FILES = 64
SLOT_DIR = "slot"
SLOT_RING_PREFIX = "slot-"
# A slot file is named <SEQ><SUFFIX>: SEQ one more than the largest in the slot when the frame is
# parked (13 digits, so names sort by it), SUFFIX 8 random characters. A writer removes only the
# files of a smaller SEQ, so concurrent writers (threads included) never delete each other's.
SLOT_SEQ_FIRST = 1000000000001
SLOT_SUFFIX_LENGTH = 8
_JPEG_MAGIC = b"\xff\xd8\xff"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


class Stream:
    """One call's end of the channel. *directory*: ``COLLHIVE_STREAM`` (None or empty: this call
    may not stream); *spec*: the document's ``stream`` (anything but a dict: it may not);
    *scrub*: what a status
    line is scrubbed with (the call's secrets, as for a log line)."""

    def __init__(
        self,
        spec: Any,
        directory: Any,
        log: Callable[[str], None],
        scrub: Callable[[str], str] = str,
    ) -> None:
        self._log = log
        self._scrub = scrub
        self._lock = threading.Lock()
        self._warned = False
        self._last = {"frame": float("-inf"), "text": float("-inf")}
        self._enabled = False
        self._dir = ""
        self._interval = 1.0
        self._max_bytes = 0
        self._kinds: frozenset[str] = frozenset()
        self._window = 0
        if not (isinstance(directory, str) and directory and isinstance(spec, dict)):
            return
        try:
            fps = _bounded(spec.get("max_fps"), 1, MAX_FPS_CEILING)
            size = _bounded(spec.get("max_frame_bytes"), 1, MAX_FRAME_BYTES_CEILING)
            kinds = spec.get("kinds")
            window = spec.get("window", 0)
            if fps is None or size is None or not isinstance(kinds, list):
                return
            self._kinds = frozenset(k for k in kinds if k in ("frame", "text"))
            self._window = window if isinstance(window, int) and window >= 0 else 0
        except Exception:  # noqa: BLE001 - never a failure of the tool
            return
        self._interval = 1.0 / fps
        self._max_bytes = size
        self._dir = directory
        self._enabled = bool(self._kinds)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def frame(self, data: Any) -> None:
        """One JPEG (bytes, bytearray or memoryview). Never raises."""
        try:
            self._frame(data)
        except Exception:  # noqa: BLE001
            self._drop("a frame could not be sent")

    def text(self, text: Any) -> None:
        """One status line. Never raises."""
        try:
            self._text(text)
        except Exception:  # noqa: BLE001
            self._drop("a status line could not be sent")

    # -- internals --

    def _frame(self, data: Any) -> None:
        if not self._enabled or "frame" not in self._kinds:
            return
        if isinstance(data, str) or not isinstance(data, (bytes, bytearray, memoryview)):
            return self._drop("stream_frame needs the bytes of a JPEG")
        data = bytes(data)
        if not data.startswith(_JPEG_MAGIC):
            return self._drop("a frame that is not a JPEG")
        if len(data) > self._max_bytes:
            return self._drop(f"a frame over {self._max_bytes} bytes")
        if not self._slot("frame"):
            return self._drop(f"frames over the rate of {round(1 / self._interval)} a second")
        self._send(b"F", data)

    def _text(self, text: Any) -> None:
        if not self._enabled or "text" not in self._kinds:
            return
        if not isinstance(text, str):
            return self._drop("stream_text needs a string")
        # The call's secrets and credential values come out first (as in a log line), before the
        # clean-up and the cut: a cut must not split a secret into something no longer matched.
        line = _CONTROL.sub(" ", self._scrub(text)).strip()[:TEXT_MAX_CHARS]
        if not line:
            return
        if not self._slot("text"):
            return self._drop(f"status lines over the rate of {round(1 / self._interval)} a second")
        self._send(b"T", line.encode("utf-8", "replace"))

    def _slot(self, kind: str) -> bool:
        with self._lock:
            now = time.monotonic()
            if now - self._last[kind] < self._interval:
                return False
            self._last[kind] = now
            return True

    def _drop(self, why: str) -> None:
        with self._lock:
            first = not self._warned
            self._warned = True
        if first:
            self._log(f"live view: {why} was dropped (later drops are not logged)")

    def _behind(self, spool: str) -> bool:
        files = pending = 0
        with os.scandir(spool) as entries:
            for entry in entries:
                files += 1
                try:
                    pending += entry.stat().st_size
                except OSError:
                    pass
        return files >= SPOOL_BACKLOG_FILES or pending >= SPOOL_BACKLOG_FRAMES * self._max_bytes

    def _send(self, kind: bytes, payload: bytes) -> None:
        spool = os.path.join(self._dir, "spool")
        slots = os.path.join(self._dir, SLOT_DIR)
        # A frame goes to the slot when the spool is full or an older one is parked there (this
        # one is newer, so it replaces it and stays after everything in the spool); text is
        # dropped instead.
        held = os.listdir(slots) if kind == b"F" else []
        park = kind == b"F" and bool(held or self._behind(spool))
        if not park and self._behind(spool):
            return self._drop("a record while the channel is behind")
        name = uuid.uuid4().hex[: SLOT_SUFFIX_LENGTH if park else 16]
        seq = SLOT_SEQ_FIRST
        if park:
            seqs = [n for n in map(_seq_of, held) if n is not None]
            seq = max(seqs) + 1 if seqs else SLOT_SEQ_FIRST
            name = f"{seq}{name}"
        path = os.path.join(self._dir, f"slot.{name}") if park else os.path.join(spool, name)
        header = b"%s %d %d\n" % (kind, len(payload), self._window)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(header)
                handle.write(payload)
            if park:
                os.replace(path, os.path.join(slots, name))  # whole or not at all
            # Never blocks: no reader (a dead relay) is ENXIO, a full pipe EAGAIN. A write of a
            # name this short to a FIFO is atomic, so concurrent writers never interleave.
            bell = os.open(os.path.join(self._dir, "bell"), os.O_WRONLY | os.O_NONBLOCK)
            try:
                os.write(bell, (SLOT_RING_PREFIX if park else "").encode() + name.encode() + b"\n")
            finally:
                os.close(bell)
            if park:
                self._forget_older(slots, seq)
        except OSError:
            # A frame already in the slot stays there: the relay takes it at the next ring or
            # at the end of the call.
            try:
                os.unlink(path)
            except OSError:
                pass
            self._drop("a frame could not be sent")

    @staticmethod
    def _forget_older(slots: str, seq: int) -> None:
        """A newer frame replaces the older ones in the slot (their rings are then skipped); the
        files of the same or a bigger sequence number are other writers' and stay."""
        for entry in os.listdir(slots):
            other = _seq_of(entry)
            if other is not None and other < seq:
                try:
                    os.unlink(os.path.join(slots, entry))
                except OSError:
                    pass


def _seq_of(name: str) -> int | None:
    head = name[: len(name) - SLOT_SUFFIX_LENGTH]
    return int(head) if len(name) > SLOT_SUFFIX_LENGTH and head.isdigit() else None


def _bounded(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        return None
    return min(value, high)
