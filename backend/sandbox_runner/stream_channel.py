"""The channel a running tool call uses to hand the chat a live view, as the runner sees it.

A call that may stream gets a directory in its sandbox (`COLLHIVE_STREAM`), made by a small
RELAY the runner starts as a second exec under the call's own identity (a service call's uid; an
environment's sandbox user). Everything here is plain `/bin/sh` plus coreutils, so it works in
any base image that already runs a tool (the runner's exec wrapper is `/bin/sh` too), and it is
sent with the exec (like the reaper), never baked into an image: an image built before this
change simply gets a relay when asked, and a shim that predates it never looks at the directory.

    <dir>/bell     a FIFO. The relay holds it open read-write and reads NAMES from it.
    <dir>/spool/   one file per record, made whole BEFORE its name is rung.
    <dir>/slot/    the "latest" slot: whole frames, each under a name of its own, normally ONE.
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

**The latest slot.** A writer never waits and never piles up, so a frame it cannot add to a full
spool would be lost, and the tool's LAST frame is the one a viewer (and the kept picture) must
not lose. So a frame that finds the spool full goes into the slot instead: made whole aside and
renamed into `slot/<id>` (a reader never sees half a frame), then the name `slot-<id>` is rung,
then the older slot files are removed. While the slot holds a frame every newer frame goes to the
slot, never the spool: so the slot's frame is always newer than everything in the spool, and the
relay, taking `slot/<id>` when it reads the ring `slot-<id>` (after the spool files rung before
it) and the newest slot file again at `_end`, keeps the order the frames were written in. A ring
whose file is gone (a newer frame replaced it) is skipped, so a stale ring can never deliver a
newer frame ahead of the spool files rung before that frame. A lost ring (a full bell) is covered
by the next ring or `_end`. The slot holds one frame per concurrent writer (one for a single
writer), so the disk and the relay's work are bounded by one more frame each; text is never
parked. Frames written by several writers at once (threads count; the window is a writer's whole
frame write, from its look at the slot to its rename) have no order to keep.

The relay frames each file it copies in an ENVELOPE with the file's own size,
`P <size> 0\n<the file's bytes>`, and the runner requires that each envelope hold exactly ONE
record whose length matches: a file with several records, or a different size, is malformed and
the channel is closed. So the number of records is the number of files the relay copies (its own
forks), and the runner charges one record per envelope header, whatever is inside.

`F` a JPEG frame, `T` a UTF-8 status line, `S` a chunk of a stream of concatenated JPEGs
(`collhive-stream frames`: a whole frame a file, or a piece of a larger one; the runner splits
them, see `JpegSplitter`), `R` the relay is ready,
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
    STREAM_CHUNK_MAX_READS,
    STREAM_HEADER_MAX_BYTES,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_RECORD_MAX_BYTES,
    STREAM_RELAY_BUFFER_BYTES,
    STREAM_SPOOL_BACKLOG_FILES,
    STREAM_SPOOL_BACKLOG_FRAMES,
    STREAM_TEXT_MAX_CHARS,
)

# The name the runner rings to learn that the relay has copied everything before it.
END_NAME = "_end"
# The slot's directory and the prefix of the name a writer rings after putting a frame there (a
# spool file's name never holds a dash).
SLOT_DIR = "slot"
SLOT_RING_PREFIX = "slot-"
# A slot file is named <SEQ><SUFFIX>: SEQ is 13 digits that begin with a 1 (so a shell reads it as a
# decimal number) and is one more than the largest in the slot when the frame is parked, the
# suffix 8 random characters. Names sort by SEQ, so "newer" is a bigger SEQ; a writer removes only
# files with a smaller SEQ than its own, so concurrent writers never delete each other's frame
# (equal SEQs both stay, and between them there is no order to keep).
SLOT_SEQ_FIRST = 1000000000001
SLOT_SUFFIX_LENGTH = 8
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
LC_ALL=C
export LC_ALL
ffd9=$(printf '\377\331')
kinds=,${COLLHIVE_STREAM_KINDS:-frame,text},
max=${COLLHIVE_STREAM_MAX_FRAME_BYTES:-0}
[ "$max" -gt 0 ] 2>/dev/null || max=2097152
# The bell is opened read-write once: opening a FIFO that way never waits for a reader, so a relay
# that is stopped between the check above and a write cannot hold this command (a write of a short
# name to a FIFO with room for thousands never waits either, and the backlog below keeps it nearly
# empty).
( exec 4<> "$dir/bell" ) 2>/dev/null || exit 0
exec 4<> "$dir/bell"
# A writer never waits for the relay: it adds nothing while the spool holds more than a few
# frames' worth of bytes or too many records (the relay is behind, or the runner has paused it).
full() {
  set -- "$dir"/spool/*
  [ -e "$1" ] || return 1
  [ "$#" -ge """
    + str(STREAM_SPOOL_BACKLOG_FILES)
    + r""" ] && return 0
  _t=$(wc -c -- "$@" 2>/dev/null | tail -n 1)
  set -- $_t
  [ "${1:-0}" -ge $((max * """
    + str(STREAM_SPOOL_BACKLOG_FRAMES)
    + r""")) ]
}
# newest_slot: sets _top to the name of the newest frame in the slot (the largest SEQ: names sort
# by it) and succeeds, or fails when the slot is empty.
newest_slot() {
  _top=
  set -- "$dir"/slot/*
  [ -e "$1" ] || return 1
  for _l; do _top=${_l##*/}; done
}
# put LETTER PAYLOAD-FILE [PARK]: the whole record in a file of its own, then its name on the bell.
# A frame (F, S) that finds the spool full, or a frame already waiting in the slot (so this one is
# newer than it), goes into the slot instead: made aside, renamed to slot/SEQSUFFIX (never half a
# frame there; SEQ is one more than the newest there), `slot-SEQSUFFIX` rung, then the files of
# a smaller SEQ removed (never another writer's of the same or a bigger one). PARK=0: a piece of
# a frame that must not replace the slot's whole one. Text is never parked: full, it is dropped.
# Returns 2 for a drop, 1 for a failure.
put() {
  _n=$(wc -c < "$2" | tr -d ' ') || return 1
  _slot=0
  if [ "$1" = T ]; then
    full && return 2
  elif newest_slot || full; then
    [ "${3:-1}" -eq 1 ] || return 2
    _slot=1
  fi
  if [ "$_slot" -eq 1 ]; then
    _k="""
    + str(SLOT_SEQ_FIRST)
    + r"""
    [ -z "$_top" ] || _k=$((${_top%????????} + 1)) || return 1
    _r=$(mktemp "$dir/slot.XXXXXXXX") || return 1
  else
    _r=$(mktemp "$dir/spool/XXXXXXXXXX") || return 1
  fi
  { printf '%s %s 0\n' "$1" "$_n"; cat -- "$2"; } > "$_r" || { rm -f "$_r"; return 1; }
  alive || { rm -f "$_r"; return 1; }
  if [ "$_slot" -eq 1 ]; then
    _id=$_k${_r##*/slot.}
    mv -f -- "$_r" "$dir/slot/$_id" || { rm -f "$_r"; return 1; }
    printf 'slot-%s\n' "$_id" >&4
    for _f in "$dir"/slot/*; do
      _b=${_f##*/}
      if [ "${_b%????????}" -lt "$_k" ] 2>/dev/null; then rm -f -- "$_f"; fi
    done
    return 0
  else
    printf '%s\n' "${_r##*/}" >&4
  fi
}
tmp=$(mktemp "$dir/XXXXXXXXXX") || exit 0
trap 'rm -f "$tmp" "$tmp.e"' EXIT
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
    # One file a frame: reads of the pipe are added to a chunk until one ends in the JPEG's end
    # marker (FF D9, which entropy data never holds: an FF in it is stuffed as FF 00), so a frame
    # that arrives in several partial reads is still ONE file and the 64-file limit counts
    # frames, not reads. The end of input ends it too. A chunk is at most STREAM_CHUNK_BYTES
    # (a larger frame goes in pieces, which the runner joins), but while the spool is full such a
    # piece is not handed over (a long frame is dropped, the splitter finds the next one). A
    # whole frame that finds the spool full is parked in the latest slot (see `put`), the newest
    # replacing the older, so the last frame is never lost; a piece of a frame is not parked.
    cont=0
    while :; do
      : > "$tmp"
      reads=0; aligned=0; eof=0; have=0
      while [ "$reads" -lt """
    + str(STREAM_CHUNK_MAX_READS)
    + r""" ]; do
        # One read of the pipe (at most a block, 64 KiB): dd says on stderr, read back with the
        # shell's own `read` (no fork), how much it read (`0+0 records in` is the end of input;
        # its third line starts with the byte count). Then the last two bytes of the chunk: `FF D9`
        # say the frame ended there, after a whole block as after a partial one (a frame of
        # exactly a block's multiple is handed over at once, not joined to the next, and no
        # chunk is cut inside a frame that fits). The chunk is bounded by its BYTES (so a frame
        # written in small pieces is still one chunk, up to a chunk's size), and by a generous
        # number of reads.
        dd bs=65536 count=1 2> "$tmp.e" >> "$tmp"
        reads=$((reads + 1))
        { read -r said; read -r _t; read -r _t; } < "$tmp.e"
        case $said in 0+0\ records\ in*) eof=1; break;; esac
        _t=${_t%%\ *}
        case $_t in ''|*[!0-9]*) have=$(wc -c < "$tmp");; *) have=$((have + _t));; esac
        said=$(tail -c 2 -- "$tmp")
        case $said in *"$ffd9") aligned=1; break;; esac
        [ "$have" -lt """
    + str(STREAM_CHUNK_BYTES - 65536)
    + r""" ] || break
      done
      [ -s "$tmp" ] || break
      # A chunk that ended on a full block (its size, or a frame of exactly that size) is looked
      # at once, here.
      if [ "$aligned" -eq 0 ]; then
        case $(tail -c 2 -- "$tmp" | od -An -tx1) in *\ ff\ d9) aligned=1;; esac
      fi
      if [ "$aligned" -eq 0 ] && [ "$eof" -eq 0 ] && full; then
        cont=1; continue
      fi
      park=0
      [ "$aligned" -eq 1 ] && [ "$cont" -eq 0 ] && park=1
      put S "$tmp" "$park"
      [ $? -ne 1 ] || break  # 2 = dropped (relay behind): keep reading, never block
      cont=1
      [ "$aligned" -eq 0 ] && [ "$eof" -eq 0 ] || cont=0
    done;;
esac
exit 0
"""
)

# The relay: made by the runner as `sh -c RELAY_SCRIPT sh <dir>`, as the call's own identity.
# It makes the directory (a path that already exists fails: nothing planted is reused), writes
# the client command, says READY on stdout and then copies, in the order rung, every record whose
# name arrives on the bell. Its stdout is the channel. Its stderr carries nothing
# unless STREAM_RELAY_TRACE is set (the tests do), when it says what the relay did with each ring,
# and the one line it writes when it stops because the channel cannot be written (see `deliver`).
RELAY_SCRIPT = (
    r"""umask 077
dir=$1
mkdir -m 0700 -- "$dir" 2>/dev/null || exit 1
mkdir -m 0700 -- "$dir/spool" "$dir/slot" "$dir/bin" || exit 1
mkfifo -- "$dir/bell" || exit 1
echo "$$" > "$dir/pid" || exit 1
cat > "$dir/bin/collhive-stream" <<'COLLHIVE_STREAM_CLIENT'
"""
    + CLIENT_SCRIPT
    + r"""COLLHIVE_STREAM_CLIENT
chmod 0700 "$dir/bin/collhive-stream" || exit 1
exec 3<> "$dir/bell" || exit 1
printf 'R 0 0\n'
trace() { [ -z "$STREAM_RELAY_TRACE" ] || printf 'relay: %s\n' "$*" >&2; }
# broken STATUS FILE: a write to the channel failed (the reader is gone, or the pipe is not
# blocking and was full): the record is cut or lost and the next would follow it as if whole, so
# the relay does not go on. It says so on stderr, removes the file and ends; the runner sees the
# channel end (and so a broken stream), never a frame that was reported delivered and was not.
broken() {
  echo "collhive-stream relay: writing the channel failed (status $1): stopping" >&2
  rm -f -- "$2"
  exit 1
}
# deliver FILE: one record a file, in an envelope that says how big the file is: a file over one
# maximum record is refused unread. The file is removed either way.
deliver() {
  size=$(wc -c < "$1")
  trace "deliver ${1##*/}: $size bytes"
  if [ "$size" -gt 0 ] && [ "$size" -le """
    + str(STREAM_RECORD_MAX_BYTES)
    + r""" ]; then
    printf 'P %s 0\n' "$size" && head -c "$size" -- "$1" || broken $? "$1"
    trace "delivered ${1##*/}"
  else
    trace "refused ${1##*/}: $size bytes, over the most a record may be or empty"
  fi
  rm -f -- "$1"
}
# take_slot ID: the slot's file of that ring, if a newer frame has not replaced it (a stale ring
# then points at nothing). It is taken by a rename, so a writer that fills the slot meanwhile
# makes a new file and rings its own name.
take_slot() {
  [ -f "$dir/slot/$1" ] || { trace "slot ring $1: no such file (stale)"; return 1; }
  mv -f -- "$dir/slot/$1" "$dir/taken" 2>/dev/null ||
    { trace "slot ring $1: cannot take it"; return 1; }
  deliver "$dir/taken"
}
# At the end of a call: the newest frame still in the slot (the largest SEQ: names sort by it),
# the others removed. (A ring lost to a full bell leaves its frame here.)
take_newest() {
  set -- "$dir"/slot/*
  [ -e "$1" ] || return 0
  _newest=
  for _o; do
    [ -z "$_newest" ] || rm -f -- "$_newest"
    _newest=$_o
  done
  take_slot "${_newest##*/}"
}
while read -r name <&3; do
  trace "ring $name"
  case $name in
    _end*)
      w=${name#_end}
      case $w in ''|*[!0-9]*) w=0;; esac
      take_newest
      printf 'E 0 %s\n' "$w"; continue;;
    slot-*)
      _id=${name#slot-}
      case $_id in
        ''|*[!A-Za-z0-9]*) trace "slot ring with a bad id: $_id";;
        *) take_slot "$_id";;
      esac
      continue;;
    ''|*[!A-Za-z0-9]*) continue;;
  esac
  f=$dir/spool/$name
  [ -f "$f" ] && deliver "$f"
done
"""
)

# Ring the bell with the end name: the relay answers `E` after everything rung before it. Does
# nothing when the relay is gone (it never blocks on a FIFO nobody reads).
FLUSH_SCRIPT = (
    r'read -r p < "$1/pid" 2>/dev/null && kill -0 "$p" 2>/dev/null && printf "%s\n" '
    + END_NAME
    + r'"$2" > "$1/bell"; exit 0'
)
# Stop the relay and remove its directory (an environment command: its sandbox user is shared).
STOP_SCRIPT = (
    'read -r p < "$1/pid" 2>/dev/null && kill "$p" 2>/dev/null; rm -rf -- "$1" 2>/dev/null; exit 0'
)

_COMPACT_AT = 256 * 1024
_TOP_KINDS = frozenset({"P", "R", "E"})
_INNER_KINDS = frozenset({"F", "T", "S"})
_TEXT_MAX_BYTES = STREAM_TEXT_MAX_CHARS * 4 + 1200
_PAYLOAD_MAX = {
    "F": STREAM_MAX_FRAME_BYTES_MAX,
    "T": _TEXT_MAX_BYTES,
    "S": STREAM_CHUNK_BYTES,
    "R": 0,
    "E": 0,
    "P": STREAM_RECORD_MAX_BYTES,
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

    The stream is the relay's own lines (`R` ready, `E` the end answer) and ENVELOPES,
    `P <size> 0` then the bytes of one spool file, which must hold exactly one record
    (`F`, `T` or `S`) whose length matches the envelope's: anything else is malformed. So the
    records in a piece are at most its envelopes, each costing a constant amount to read.

    A read offset moves through the buffer and the consumed front is cut once per piece (or when
    it grows large), not once per record."""

    def __init__(self, *, max_buffer: int = STREAM_RELAY_BUFFER_BYTES) -> None:
        self._buffer = bytearray()
        self._off = 0
        self._max_buffer = max_buffer

    def feed(self, data: bytes) -> list[Record]:
        """The records *data* completes."""
        buffer = self._buffer
        buffer.extend(data)
        out: list[Record] = []
        try:
            while True:
                end = buffer.find(b"\n", self._off, self._off + STREAM_HEADER_MAX_BYTES + 1)
                if end == -1:
                    if len(buffer) - self._off > STREAM_HEADER_MAX_BYTES:
                        raise StreamProtocolError("a record header is too long")
                    return out
                kind, length, window = self._parse_header(
                    bytes(buffer[self._off : end]), _TOP_KINDS
                )
                if kind != "P":
                    out.append(Record(kind, window, b""))
                    self._off = end + 1
                    continue
                if len(buffer) - (end + 1) < length:
                    if len(buffer) - self._off > self._max_buffer:
                        raise StreamProtocolError("the channel's buffer is full")
                    return out
                body = bytes(buffer[end + 1 : end + 1 + length])
                out.append(self._record_of(body))
                self._off = end + 1 + length
                if self._off >= _COMPACT_AT:
                    del buffer[: self._off]
                    self._off = 0
        finally:
            if self._off:
                del buffer[: self._off]
                self._off = 0

    def _record_of(self, body: bytes) -> Record:
        """The ONE record an envelope holds, exactly."""
        end = body.find(b"\n", 0, STREAM_HEADER_MAX_BYTES + 1)
        if end == -1:
            raise StreamProtocolError("an envelope holds no record")
        kind, length, window = self._parse_header(body[:end], _INNER_KINDS)
        if len(body) != end + 1 + length:
            raise StreamProtocolError("an envelope does not hold exactly one record")
        return Record(kind, window, body[end + 1 :])

    @staticmethod
    def _parse_header(line: bytes, kinds: frozenset[str]) -> tuple[str, int, int]:
        parts = line.split(b" ")
        if len(parts) != 3:
            raise StreamProtocolError("a record header is malformed")
        kind = parts[0].decode("ascii", "replace")
        if kind not in kinds:
            raise StreamProtocolError("a record has an unknown kind")
        for number in parts[1:]:
            if not number.isdigit() or len(number) > 10:
                raise StreamProtocolError("a record header has a bad number")
        length, window = int(parts[1]), int(parts[2])
        if length > _PAYLOAD_MAX[kind]:
            raise StreamProtocolError("a record is larger than its kind allows")
        return kind, length, window


def envelope(kind: str, payload: bytes, window: int = 0) -> bytes:
    """What the relay writes for a spool file holding one record (for tests and fixtures)."""
    body = f"{kind} {len(payload)} {window}\n".encode() + payload
    return f"P {len(body)} 0\n".encode() + body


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
