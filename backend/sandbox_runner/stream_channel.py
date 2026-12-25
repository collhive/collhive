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

from dataclasses import dataclass

from backend.constants import (
    STREAM_CHUNK_BYTES,
    STREAM_HEADER_MAX_BYTES,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_RELAY_BUFFER_BYTES,
    STREAM_TEXT_MAX_CHARS,
)

# The name the runner rings to learn that the relay has copied everything before it.
END_NAME = "_end"
CLIENT_COMMAND = "collhive-stream"

CLIENT_SCRIPT = r"""#!/bin/sh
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
put() {
  _n=$(wc -c < "$2" | tr -d ' ') || return 1
  _r=$(mktemp "$dir/spool/XXXXXXXXXX") || return 1
  { printf '%s %s 0\n' "$1" "$_n"; cat -- "$2"; } > "$_r" || { rm -f "$_r"; return 1; }
  alive || { rm -f "$_r"; return 1; }
  printf '%s\n' "${_r##*/}" > "$dir/bell"
}
tmp=$(mktemp "$dir/spool/XXXXXXXXXX") || exit 0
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
      put S "$tmp" || break
    done;;
esac
exit 0
"""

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
  if [ -f "$f" ]; then cat -- "$f"; rm -f -- "$f"; fi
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
    """Records out of the relay's stdout, which arrives in arbitrary pieces."""

    def __init__(self, *, max_buffer: int = STREAM_RELAY_BUFFER_BYTES) -> None:
        self._buffer = bytearray()
        self._max_buffer = max_buffer
        self._header: tuple[str, int, int] | None = None

    def feed(self, data: bytes) -> list[Record]:
        self._buffer.extend(data)
        out: list[Record] = []
        while True:
            if self._header is None:
                end = self._buffer.find(b"\n", 0, STREAM_HEADER_MAX_BYTES + 1)
                if end == -1:
                    if len(self._buffer) > STREAM_HEADER_MAX_BYTES:
                        raise StreamProtocolError("a record header is too long")
                    return out
                self._header = self._parse_header(bytes(self._buffer[:end]))
                del self._buffer[: end + 1]
            kind, length, window = self._header
            if len(self._buffer) < length:
                if len(self._buffer) > self._max_buffer:
                    raise StreamProtocolError("the channel's buffer is full")
                return out
            out.append(Record(kind, window, bytes(self._buffer[:length])))
            del self._buffer[:length]
            self._header = None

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


class JpegSplitter:
    """Whole JPEGs out of a byte stream of concatenated ones (`collhive-stream frames`).

    A frame starts at SOI (FF D8 FF) and is walked marker by marker - segments by their length,
    the entropy data of a scan until a marker that is not a stuffed FF00, a restart or fill - so
    an embedded thumbnail's own SOI/EOI does not end it early. A frame that is bad or over
    *max_frame_bytes* is dropped (counted) and the stream resynchronises at the next SOI.
    Progress is kept between pieces, so a frame is scanned once, whatever the piece size."""

    def __init__(self, max_frame_bytes: int) -> None:
        self._max = max_frame_bytes
        self._buffer = bytearray()
        self._pos = 0
        self._in_scan = False
        self.dropped = 0

    def feed(self, data: bytes) -> list[bytes]:
        self._buffer.extend(data)
        frames: list[bytes] = []
        while True:
            start = self._buffer.find(b"\xff\xd8\xff")
            if start == -1:
                # No frame start: keep a possible beginning of one split across pieces.
                del self._buffer[:-2]
                self._reset()
                return frames
            if start:
                del self._buffer[:start]
                self._reset()
            try:
                end = self._advance()
            except _Bad:
                self.dropped += 1
                del self._buffer[:3]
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

    def _advance(self) -> int | None:
        buf = self._buffer
        pos = self._pos
        while True:
            if pos > self._max or len(buf) > self._max + 2 * STREAM_CHUNK_BYTES:
                raise _Bad
            if self._in_scan:
                i = buf.find(b"\xff", pos)
                while True:
                    if i == -1:
                        self._pos = len(buf)
                        return None
                    if i + 1 >= len(buf):
                        self._pos = i
                        return None
                    nxt = buf[i + 1]
                    if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:
                        i = buf.find(b"\xff", i + 2)
                    elif nxt == 0xFF:
                        i += 1
                    else:
                        break
                self._in_scan = False
                pos = i
                continue
            if pos + 2 > len(buf):
                self._pos = pos
                return None
            if buf[pos] != 0xFF:
                raise _Bad
            marker = buf[pos + 1]
            if marker == 0xFF:
                pos += 1
            elif marker == 0xD9:
                return pos + 2
            elif marker in (0x00, 0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
                pos += 2
            else:
                if pos + 4 > len(buf):
                    self._pos = pos
                    return None
                length = (buf[pos + 2] << 8) | buf[pos + 3]
                if length < 2:
                    raise _Bad
                if pos + 2 + length > len(buf):
                    self._pos = pos
                    return None
                pos += 2 + length
                if marker == 0xDA:
                    self._in_scan = True
