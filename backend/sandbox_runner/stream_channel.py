"""The channel a running tool call uses to hand the chat a live view, as the runner sees it.

A call that may stream gets a directory in its sandbox (`COLLHIVE_STREAM`), made by a small
RELAY the runner starts as a second exec under the call's own identity (a service call's uid; an
environment's sandbox user). Everything here is plain `/bin/sh` plus coreutils, so it works in
any base image that already runs a tool (the runner's exec wrapper is `/bin/sh` too), and it is
sent with the exec (like the reaper), never baked into an image: an image built before this
change simply gets a relay when asked, and a shim that predates it never looks at the directory.

    <dir>/bell     a FIFO. The relay holds it open read-write and reads NAMES from it.
    <dir>/spool/   one file per record, made whole BEFORE its name is rung.
    <dir>/pid      the relay's pid (a writer checks it is alive before ringing).
    <dir>/bin/collhive-stream   the command for shell tools (`CLIENT_SCRIPT`).

**One record, one file.** A writer builds the whole record in a file of its own, then writes its
short name (well under PIPE_BUF) as one line to the bell. A write of that size to a FIFO is
atomic, so any number of writers - threads, processes, a shell and a Python shim at once - never
interleave anything, whatever the size of a frame (a frame of 2 MiB is one file, not a pipe
write). The relay is the only reader: for each name it copies the file to its stdout (which the
runner reads over the Docker exec stream) and deletes it. No lock, no sequence number.

**A record** is an ASCII header line then exactly that many bytes, no trailer:

    <kind> <length> <window>\\n<length bytes>

`F` a JPEG frame, `T` a UTF-8 status line, `S` a chunk of a stream of concatenated JPEGs
(`collhive-stream frames`: the runner splits them, see `JpegSplitter`), `R` the relay is ready,
`E` the answer to the `_end` name (everything rung before it has been copied). *window* is the
request a record belongs to (0: any), so a late frame of a request that ended is never shown as
the next request's.

Writers never block on a dead relay: the shims open the bell non-blocking, the shell command
checks the pid first. A channel that breaks the format is closed (`StreamProtocolError`): the
call itself is never affected, it only stops streaming.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from backend.constants import (
    STREAM_CHUNK_BYTES,
    STREAM_HEADER_MAX_BYTES,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_RECORD_MAX_BYTES,
    STREAM_RELAY_BUFFER_BYTES,
    STREAM_SPOOL_BACKLOG_MAX,
    STREAM_TEXT_MAX_CHARS,
)

# The name the runner rings to learn that the relay has copied everything before it.
END_NAME = "_end"
CLIENT_COMMAND = "collhive-stream"

CLIENT_SCRIPT = (
    r"""#!/bin/sh
# collhive-stream: show the chat a live view while this command runs.
#   collhive-stream frame FILE.jpg   one JPEG
#   collhive-stream text LINE...     one status line
#   collhive-stream frames           concatenated JPEGs on stdin, until it ends
#                          e.g. ffmpeg ... -f image2pipe -c:v mjpeg - | collhive-stream frames
# Best effort: with no channel (the tool may not stream) it does nothing and exits 0. The runner
# applies the frame rate; the size and kind limits are applied here too.
case "$1" in
  frame) [ $# -eq 2 ] || { echo "usage: collhive-stream frame FILE.jpg" >&2; exit 2; };;
  text) [ $# -ge 2 ] || { echo "usage: collhive-stream text LINE..." >&2; exit 2; };;
  frames) [ $# -eq 1 ] || { echo "usage: collhive-stream frames < jpegs" >&2; exit 2; };;
  *) echo "usage: collhive-stream frame FILE.jpg | text LINE... | frames" >&2; exit 2;;
esac
dir=${COLLHIVE_STREAM:-}
[ -n "$dir" ] && [ -d "$dir/spool" ] && [ -p "$dir/bell" ] || exit 0
alive() { read -r _p < "$dir/pid" 2>/dev/null && kill -0 "$_p" 2>/dev/null; }
alive || exit 0
kinds=,${COLLHIVE_STREAM_KINDS:-frame,text},
max=${COLLHIVE_STREAM_MAX_FRAME_BYTES:-0}
# put LETTER PAYLOAD-FILE: the whole record in a file of its own, then its name on the bell.
# A writer never waits for the relay: it adds nothing while MAX records already wait in the spool
# (the relay is behind or paused by the runner), so the spool stays a few records and a bell write
# (a short name, the FIFO holds thousands) always finds room.
full() { set -- "$dir"/spool/*; [ -e "$1" ] && [ "$#" -ge "$limit" ]; }
put() {
  full && return 2
  _n=$(wc -c < "$2" | tr -d ' ') || return 1
  _r=$(mktemp "$dir/spool/XXXXXXXXXX") || return 1
  { printf '%s %s 0\n' "$1" "$_n"; cat -- "$2"; } > "$_r" || { rm -f "$_r"; return 1; }
  alive || { rm -f "$_r"; return 1; }
  printf '%s\n' "${_r##*/}" > "$dir/bell"
}
limit="""
    + str(STREAM_SPOOL_BACKLOG_MAX)
    + r"""
full && exit 0
tmp=$(mktemp "$dir/spool/XXXXXXXXXX") || exit 0
limit=$((limit + 1))  # this command's own scratch file waits in the spool too
trap 'rm -f "$tmp"' EXIT
case "$1" in
  frame)
    case $kinds in *,frame,*) ;; *) exit 0;; esac
    [ -f "$2" ] && [ -r "$2" ] || { echo "collhive-stream: cannot read $2" >&2; exit 1; }
    n=$(wc -c < "$2" | tr -d ' ')
    [ "$n" -gt 0 ] || exit 0
    [ "$max" -eq 0 ] || [ "$n" -le "$max" ] || exit 0
    [ "$(head -c 3 -- "$2" | od -An -tx1 | tr -d ' \n')" = ffd8ff ] || exit 0
    put F "$2";;
  text)
    case $kinds in *,text,*) ;; *) exit 0;; esac
    shift
    printf '%s' "$*" | tr '\r\n\t' '   ' | head -c 1200 > "$tmp"
    [ -s "$tmp" ] || exit 0
    put T "$tmp";;
  frames)
    case $kinds in *,frame,*) ;; *) cat > /dev/null; exit 0;; esac
    while :; do
      dd bs=65536 count=1 of="$tmp" 2>/dev/null
      [ -s "$tmp" ] || break
      put S "$tmp"
      [ $? -ne 1 ] || break  # 2 = dropped (relay behind): keep reading, never block
    done;;
esac
exit 0
"""
)

# The relay: made by the runner as `sh -c RELAY_SCRIPT sh <dir>`, as the call's own identity.
# It makes the directory (a path that already exists fails: nothing planted is reused), writes
# the client command, says READY on stdout and then copies, in the order rung, every record whose
# name arrives on the bell. Its stdout is the channel; stderr carries nothing.
RELAY_SCRIPT = (
    r"""umask 077
dir=$1
mkdir -m 0700 -- "$dir" 2>/dev/null || exit 1
mkdir -m 0700 -- "$dir/spool" "$dir/bin" || exit 1
mkfifo -- "$dir/bell" || exit 1
echo "$$" > "$dir/pid" || exit 1
cat > "$dir/bin/collhive-stream" <<'COLLHIVE_STREAM_CLIENT'
"""
    + CLIENT_SCRIPT
    + r"""COLLHIVE_STREAM_CLIENT
chmod 0700 "$dir/bin/collhive-stream" || exit 1
exec 3<> "$dir/bell" || exit 1
printf 'R 0 0\n'
while read -r name <&3; do
  case $name in
    _end) printf 'E 0 0\n'; continue;;
    ''|*[!A-Za-z0-9]*) continue;;
  esac
  f=$dir/spool/$name
  if [ -f "$f" ]; then
    # One record a file: a longer one is refused unread, and a file that grows meanwhile is cut.
    size=$(wc -c < "$f")
    if [ "$size" -le """
    + str(STREAM_RECORD_MAX_BYTES)
    + r""" ]; then
      head -c """
    + str(STREAM_RECORD_MAX_BYTES)
    + r""" -- "$f"
    fi
    rm -f -- "$f"
  fi
done
"""
)

# Ring the bell with the end name: the relay answers `E` after everything rung before it. Does
# nothing when the relay is gone (it never blocks on a FIFO nobody reads).
FLUSH_SCRIPT = (
    r'read -r p < "$1/pid" 2>/dev/null && kill -0 "$p" 2>/dev/null && printf "%s\n" '
    + END_NAME
    + r' > "$1/bell"; exit 0'
)
# Stop the relay and remove its directory (an environment command: its sandbox user is shared).
STOP_SCRIPT = (
    'read -r p < "$1/pid" 2>/dev/null && kill "$p" 2>/dev/null; rm -rf -- "$1" 2>/dev/null; exit 0'
)

_COMPACT_AT = 256 * 1024
_KINDS = {"F", "T", "S", "R", "E"}
_TEXT_MAX_BYTES = STREAM_TEXT_MAX_CHARS * 4 + 1200
_PAYLOAD_MAX = {
    "F": STREAM_MAX_FRAME_BYTES_MAX,
    "T": _TEXT_MAX_BYTES,
    "S": STREAM_CHUNK_BYTES,
    "R": 0,
    "E": 0,
}


class StreamProtocolError(Exception):
    """The channel broke the record format: it is closed, the call is not affected."""


@dataclass(frozen=True, slots=True)
class Record:
    kind: str
    window: int
    data: bytes


class RecordParser:
    """Records out of the relay's stdout, which arrives in arbitrary pieces.

    A read offset moves through the buffer and the consumed front is cut once per piece (or when
    it grows large), not once per record: a flood of tiny records costs a few operations each."""

    def __init__(self, *, max_buffer: int = STREAM_RELAY_BUFFER_BYTES) -> None:
        self._buffer = bytearray()
        self._off = 0
        self._max_buffer = max_buffer
        self._header: tuple[str, int, int] | None = None

    def feed(self, data: bytes) -> list[Record]:
        """The records *data* completes."""
        buffer = self._buffer
        buffer.extend(data)
        out: list[Record] = []
        try:
            while True:
                if self._header is None:
                    end = buffer.find(b"\n", self._off, self._off + STREAM_HEADER_MAX_BYTES + 1)
                    if end == -1:
                        if len(buffer) - self._off > STREAM_HEADER_MAX_BYTES:
                            raise StreamProtocolError("a record header is too long")
                        return out
                    self._header = self._parse_header(bytes(buffer[self._off : end]))
                    self._off = end + 1
                kind, length, window = self._header
                if len(buffer) - self._off < length:
                    if len(buffer) - self._off > self._max_buffer:
                        raise StreamProtocolError("the channel's buffer is full")
                    return out
                out.append(Record(kind, window, bytes(buffer[self._off : self._off + length])))
                self._off += length
                self._header = None
                if self._off >= _COMPACT_AT:
                    del buffer[: self._off]
                    self._off = 0
        finally:
            if self._off:
                del buffer[: self._off]
                self._off = 0

    @staticmethod
    def _parse_header(line: bytes) -> tuple[str, int, int]:
        parts = line.split(b" ")
        if len(parts) != 3:
            raise StreamProtocolError("a record header is malformed")
        kind = parts[0].decode("ascii", "replace")
        if kind not in _KINDS:
            raise StreamProtocolError("a record has an unknown kind")
        for number in parts[1:]:
            if not number.isdigit() or len(number) > 10:
                raise StreamProtocolError("a record header has a bad number")
        length, window = int(parts[1]), int(parts[2])
        if length > _PAYLOAD_MAX[kind]:
            raise StreamProtocolError("a record is larger than its kind allows")
        return kind, length, window


class _Bad(Exception):
    pass


# A marker that ends entropy data: FF and a byte that is not a stuffed zero, a restart or a fill.
_SCAN_END = re.compile(rb"\xff[\x01-\xcf\xd8-\xfe]")
# Markers with no length: stuffing/TEM/restarts/SOI, each after any run of fill bytes.
_STANDALONE = re.compile(rb"(?:\xff+[\x00\x01\xd0-\xd8])+")
_FILL = re.compile(rb"\xff+")


class JpegSplitter:
    """Whole JPEGs out of a byte stream of concatenated ones (`collhive-stream frames`).

    A frame starts at SOI (FF D8 FF) and is walked marker by marker - segments by their length,
    the entropy data of a scan until a marker that is not a stuffed FF00, a restart or fill - so
    an embedded thumbnail's own SOI/EOI does not end it early. A frame that is bad or over
    *max_frame_bytes* is dropped (counted) and the stream resynchronises at the next SOI after
    the point where it went wrong.

    Linear in the bytes fed: a byte is looked at by a few regular-expression scans (C speed;
    stuffing, fill and restart runs are skipped whole) and never again - progress is kept between
    pieces, the search for a start does not begin again inside a frame being read, and a bad
    frame's bytes up to its failure are consumed with it. So a hostile stream costs time in
    proportion to its size, never more."""

    def __init__(self, max_frame_bytes: int) -> None:
        self._max = max_frame_bytes
        self._buffer = bytearray()
        self._pos = 0
        self._in_scan = False
        self._started = False
        self._failed_at = 0
        self.dropped = 0

    def feed(self, data: bytes) -> list[bytes]:
        self._buffer.extend(data)
        frames: list[bytes] = []
        while True:
            if not self._started:
                start = self._buffer.find(b"\xff\xd8\xff")
                if start == -1:
                    # No frame start: keep a possible beginning of one split across pieces.
                    del self._buffer[:-2]
                    return frames
                del self._buffer[:start]
                self._started = True
                self._pos = 0
                self._in_scan = False
            try:
                end = self._advance()
            except _Bad:
                self.dropped += 1
                del self._buffer[: max(3, self._failed_at)]
                self._reset()
                continue
            if end is None:
                return frames
            frames.append(bytes(self._buffer[:end]))
            del self._buffer[:end]
            self._reset()

    def _reset(self) -> None:
        self._pos = 0
        self._in_scan = False
        self._started = False

    def _bad(self, pos: int) -> _Bad:
        self._failed_at = pos
        return _Bad()

    def _advance(self) -> int | None:
        buf = self._buffer
        pos = self._pos
        while True:
            if pos > self._max or len(buf) > self._max + 2 * STREAM_CHUNK_BYTES:
                raise self._bad(pos)
            if self._in_scan:
                found = _SCAN_END.search(buf, pos)
                if found is None:
                    # Everything is entropy data; a last FF may be the start of a marker.
                    self._pos = len(buf) - 1 if buf.endswith(b"\xff") else len(buf)
                    return None
                pos = found.start()
                self._in_scan = False
                continue
            standalone = _STANDALONE.match(buf, pos)
            if standalone is not None:
                pos = standalone.end()
                continue
            if pos + 2 > len(buf):
                self._pos = pos
                return None
            if buf[pos] != 0xFF:
                raise self._bad(pos)
            # Fill bytes: the marker is the byte after the last FF of the run.
            pos = _FILL.match(buf, pos).end() - 1  # type: ignore[union-attr]
            if pos + 2 > len(buf):
                self._pos = pos
                return None
            marker = buf[pos + 1]
            if marker == 0xD9:
                return pos + 2
            if pos + 4 > len(buf):
                self._pos = pos
                return None
            length = (buf[pos + 2] << 8) | buf[pos + 3]
            if length < 2:
                raise self._bad(pos)
            if pos + 2 + length > len(buf):
                self._pos = pos
                return None
            pos += 2 + length
            if marker == 0xDA:
                self._in_scan = True
