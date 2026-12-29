"""Sandboxes on Docker, inside the sandbox runner.

`DockerWorkspaceBackend` implements pydantic-ai's workspace protocol
(`pydantic_ai.workspaces`: `WorkspaceBackend`, `SupportsCommands`,
`SupportsFilesystem`) over one hardened container per sandbox, and passes
the protocol's conformance kit (against a real daemon in
`backend/tests/integration/test_docker_workspace_conformance.py`, and
against an emulated daemon that runs real subprocesses in
`backend/tests/unit/test_docker_workspace_emulated_conformance.py`).

This is the only module that imports `aiodocker` (an import-linter contract
in `.importlinter`), so nothing but the sandbox runner can reach Docker.

What it reuses rather than re-implements (rule 1c):

- pydantic-ai's protocol, typed errors (`WorkspaceUnavailableError`,
  `WorkspaceTimeoutError`, `WorkspaceOutputLimitError`), `CommandResult`,
  `WorkspaceRef` and `validate_timeout`;
- pydantic-ai's shell-derived filesystem (`_ShellFilesystem`, the protocol's
  own "portability floor") for stat, listing, mkdir, remove and realpath:
  the root filesystem is read-only and `/work` is a tmpfs, which Docker's
  archive API cannot write to, so file operations run as commands — the
  same exec path and user as every tool. Reads and writes are NOT reused:
  its read sizes itself from a prior stat (so `read_bytes_bounded` caps
  while reading, 1 MiB per command), and its write pastes 64 K of base64
  into argv per command (16 MiB took ~50 s on a real daemon; `write_bytes`
  streams the file to stdin in one command, ~0.4 s);
- aiodocker's container create/start/delete/inspect, `exec` and its
  multiplexed output `Stream`.

What it adds: the hardened create body (ONE function,
`build_container_create_body`), and an exec that streams output, counts it
while reading and stops the command at the cap, the timeout or a
cancellation. Docker has no "kill this exec" call, so a stop is a second,
fixed exec — the reaper (`_REAP_SCRIPT`) — that kills every process in the
sandbox not belonging to a command still in flight (each in-flight command
is recognised by the unique `COLLHIVE_EXEC_ID` in its environment), and checks
nothing survived. If the reaper cannot run or anything survives, the whole
sandbox is destroyed (`SandboxDestroyedError`).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import aiodocker
import aiohttp
from aiodocker.exceptions import DockerError
from aiodocker.jsonstream import json_stream_stream
from pydantic_ai.workspaces import (
    CommandResult,
    FileEntry,
    SupportsCommands,
    SupportsFilesystem,
    WorkspaceBackend,
    WorkspaceCommand,
    WorkspaceError,
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)
from pydantic_ai.workspaces.protocol import validate_timeout

# The protocol's own shell-derived filesystem and its parent-directory
# checks. Private in pydantic-ai, so they are imported in exactly this one place and pinned by
# backend/tests/unit/test_docker_workspace_backend.py; the hash-pinned lock
# means it only changes on a deliberate pydantic-ai upgrade.
from pydantic_ai.workspaces.workspace import _SHELL_CHECK_PARENTS, _ShellFilesystem

from backend.constants import (
    DEFAULT_SANDBOX_CPUS,
    DEFAULT_SANDBOX_MEMORY_MIB,
    DEFAULT_SANDBOX_RUNNER_ID,
    DEFAULT_SANDBOX_WORK_MIB,
    DEFAULT_SERVICE_CALL_NPROC,
    DEFAULT_SERVICE_MEMORY_MIB,
    DOCKER_PING_TIMEOUT_SECONDS,
    EGRESS_PROXY_ALIAS,
    ENVIRONMENT_CONTAINER_GID,
    ENVIRONMENT_CONTAINER_PIDS_LIMIT,
    ENVIRONMENT_CONTAINER_SHM_BYTES,
    ENVIRONMENT_CONTAINER_UID,
    ENVIRONMENT_EXEC_DRAIN_GRACE_SECONDS,
    ENVIRONMENT_EXEC_FIRST_POLL_SECONDS,
    ENVIRONMENT_EXEC_GONE_RECHECK_SECONDS,
    ENVIRONMENT_EXEC_KILL_TIMEOUT_SECONDS,
    ENVIRONMENT_EXEC_POLL_INTERVAL_SECONDS,
    ENVIRONMENT_FILE_MAX_BYTES,
    ENVIRONMENT_FILE_OP_TIMEOUT_SECONDS,
    ENVIRONMENT_LABEL_CREATED_AT,
    ENVIRONMENT_LABEL_DAEMON_PREFIX,
    ENVIRONMENT_LABEL_DAEMON_STDIN,
    ENVIRONMENT_LABEL_DAEMON_UIDS,
    ENVIRONMENT_LABEL_DAEMONS,
    ENVIRONMENT_LABEL_DEFINITION_HASH,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
    ENVIRONMENT_LABEL_GPU,
    ENVIRONMENT_LABEL_IDLE_TTL,
    ENVIRONMENT_LABEL_MANAGED,
    ENVIRONMENT_LABEL_MAX_LIFETIME,
    ENVIRONMENT_LABEL_RUNNER_ID,
    ENVIRONMENT_LABEL_SANDBOX_NETWORK,
    ENVIRONMENT_LABEL_SERVICE_CALL_NPROC,
    ENVIRONMENT_LABEL_SERVICE_DAEMONS,
    ENVIRONMENT_LABEL_SERVICE_MAX_CALLS,
    ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB,
    ENVIRONMENT_LABEL_SERVICE_PROXY_ENV,
    ENVIRONMENT_LABEL_SESSION_ID,
    ENVIRONMENT_RUNTIMES,
    ENVIRONMENT_SANDBOX_NETWORK_NAME_PREFIX,
    ENVIRONMENT_TMP_TMPFS_BYTES,
    ENVIRONMENT_WORK_DIR,
    SANDBOX_CPUS_MAX,
    SANDBOX_CPUS_MIN,
    SANDBOX_INSPECT_TIMEOUT_SECONDS,
    SANDBOX_MEMORY_MIB_MAX,
    SANDBOX_MEMORY_MIB_MIN,
    SANDBOX_WORK_MIB_MAX,
    SANDBOX_WORK_MIB_MIN,
    SANDBOX_WORKSPACE_PROGRAM_LABEL,
    SERVICE_CALL_CLEANUP_EXEC_TIMEOUT_SECONDS,
    SERVICE_CALL_CLEANUP_ROUND_PAUSE_SECONDS,
    SERVICE_CALL_CLEANUP_ROUNDS,
    SERVICE_CALL_CLEANUP_TOTAL_SECONDS,
    SERVICE_CALL_STDERR_MAX_BYTES,
    SERVICE_CALL_UID_MAX,
    SERVICE_CALL_UID_MIN,
    SERVICE_DAEMON_UID_MAX,
    SERVICE_DAEMON_UID_MIN,
    SERVICE_DATA_DIR,
    SERVICE_DATA_ENV,
    SERVICE_DATA_GID,
    SERVICE_DATA_LABEL_READONLY,
    SERVICE_DATA_LABEL_SERVICE_ID,
    SERVICE_DATA_LABEL_SIZE_MB,
    SERVICE_DATA_LABEL_UNLOCKED,
    SERVICE_DATA_READONLY_ENV,
    SERVICE_DATA_VOLUME_PREFIX,
    SERVICE_SANDBOX_PIDS_BASE,
    SERVICE_SHM_BYTES,
    SERVICE_TMP_TMPFS_BYTES,
    STREAM_PAUSE_MAX_SECONDS,
    WORKSPACE_DAEMON_MAX_JSON_BYTES,
    WORKSPACE_DAEMON_WORK_GID,
    service_call_tmpdir,
)
from backend.sandbox_runner.gpus import GpuDevice, gpu_host_config
from backend.sandbox_runner.stream_channel import FLUSH_SCRIPT, RELAY_SCRIPT, STOP_SCRIPT

logger = logging.getLogger(__name__)

PROVIDER = "collhive-docker"
"""`WorkspaceRef.provider` of every sandbox."""

_MIB = 1024 * 1024
_NANO_CPUS_PER_CPU = 1_000_000_000
_EXEC_MARKER_ENV = "COLLHIVE_EXEC_ID"
_REAP_SKIP_UIDS_ENV = "COLLHIVE_REAP_SKIP_UIDS"
# What the reaper leaves alone in a service sandbox: the call pool and, right after it, the
# daemons' uids (a daemon is long-lived by design, never a leftover of a stopped command).
_SERVICE_UID_RANGE = f"{SERVICE_CALL_UID_MIN}-{SERVICE_DAEMON_UID_MAX}"
# What the reaper leaves alone in a WORKSPACE sandbox with daemons: the daemons' uids only (no
# call pool there). A sandbox without daemons runs the reaper exactly as before.
_DAEMON_UID_RANGE = f"{SERVICE_DAEMON_UID_MIN}-{SERVICE_DAEMON_UID_MAX}"

# Every argv runs through this fixed wrapper: `exec "$@"` hands the argv to
# the kernel with each item as one literal argument (no word splitting, no
# expansion — the conformance kit's `test_argv_items_are_literal`), and a
# missing program exits 127 the way `sh` reports it, instead of failing the
# Docker exec itself. The user's argv is never interpolated into a script.
_ARGV_WRAPPER: tuple[str, ...] = ("/bin/sh", "-c", 'exec "$@"', "sh")
# The same for a command that may stream: the call's channel directory (`COLLHIVE_STREAM`, in
# its environment) puts `collhive-stream` on its PATH, whatever PATH the image has.
_STREAM_ARGV_WRAPPER: tuple[str, ...] = (
    "/bin/sh",
    "-c",
    'PATH="$COLLHIVE_STREAM/bin:$PATH"; export PATH; exec "$@"',
    "sh",
)

# The reaper: run after a command is force-stopped (timeout, output cap,
# cancellation). It SIGKILLs every process in the sandbox except PID 1
# (docker-init), the keepalive (the oldest other process), itself and its
# children, and processes carrying the marker of a command still in flight
# in this runner ("$@"), then checks again after a short pause and exits 3
# if anything survived. So a child that cleared its environment (`env -i`)
# or left the command's process group is caught too: being unmarked is
# enough. It refuses to run (exit 4) anywhere PID 1 is not docker-init, so
# it can never sweep a host. A non-zero exit — or a reaper that cannot even
# start (a fork bomb at the pids limit) — destroys the sandbox.
_REAP_SCRIPT = r"""
{ read -r init < /proc/1/comm; } 2>/dev/null
[ "$init" = docker-init ] || exit 4
self=$$
allowed=" $* "
reap() {
  oldest=; oldest_t=
  for p in /proc/[0-9]*; do
    pid=${p#/proc/}
    case "$pid" in 1|"$self") continue;; esac
    { read -r st < "$p/stat"; } 2>/dev/null || continue
    st=${st##*) }
    set -- $st
    [ "$2" = "$self" ] && continue
    if [ -z "$oldest_t" ] || [ "${20}" -lt "$oldest_t" ]; then oldest=$pid; oldest_t=${20}; fi
  done
  found=0
  for p in /proc/[0-9]*; do
    pid=${p#/proc/}
    case "$pid" in 1|"$self"|"$oldest") continue;; esac
    { read -r st < "$p/stat"; } 2>/dev/null || continue
    st=${st##*) }
    set -- $st
    [ "$1" = Z ] && continue
    [ "$2" = "$self" ] && continue
    if [ -n "$COLLHIVE_REAP_SKIP_UIDS" ]; then
      # A service sandbox: a call's processes run as pool uids this user can
      # neither read nor signal; the call's own cleanup owns them.
      u=
      {
        while read -r k v _; do [ "$k" = Uid: ] && { u=$v; break; }; done < "$p/status"
      } 2>/dev/null
      if [ -n "$u" ] && [ "$u" -ge "${COLLHIVE_REAP_SKIP_UIDS%-*}" ] \
        && [ "$u" -le "${COLLHIVE_REAP_SKIP_UIDS#*-}" ]; then continue; fi
    fi
    keep=
    for a in $allowed; do
      if grep -qxzF "COLLHIVE_EXEC_ID=$a" "$p/environ" 2>/dev/null; then keep=1; break; fi
    done
    [ -n "$keep" ] && continue
    found=1
    [ "$mode" = kill ] && kill -KILL "$pid" 2>/dev/null
  done
}
mode=kill; reap
sleep 0.2
mode=check; reap
[ "$found" = 0 ] || exit 3
exit 0
"""

# Service call cleanup. The count runs as the sandbox user
# and reads each process's real uid from `/proc/<pid>/status` (readable by
# every uid, even for a non-dumpable process): exit 0 when none has uid $1.
_COUNT_UID_SCRIPT = r"""
for p in /proc/[0-9]*; do
  v=
  { while read -r k u _; do [ "$k" = Uid: ] && { v=$u; break; }; done < "$p/status"; } 2>/dev/null
  [ "$v" = "$1" ] && exit 1
done
exit 0
"""
# Run AS the uid: remove everything it owns that outlives a process - files
# and directories under the three writable places (`/tmp`, `/dev/shm`, and the
# POSIX message queues of `/dev/mqueue`, which is its own filesystem) and the
# SysV shm / msg / sem objects it owns or created (`ipcrm`, ids from
# `/proc/sysvipc/*`: fields 8 and 10, sem: 5 and 7) - then fail unless none is
# left (a directory another uid put something into cannot be removed: that is
# a failed cleanup).
_IPC_FUNCTION = r"""
ipc() {
  case $1 in shm) flag=-m;; msg) flag=-q;; sem) flag=-s;; esac
  {
    while read -r key id perms f4 f5 f6 f7 f8 f9 f10 _; do
      case $id in ''|*[!0-9]*) continue;; esac
      if [ "$1" = sem ]; then u=$f5; c=$f7; else u=$f8; c=$f10; fi
      if [ "$u" = "$uid" ] || [ "$c" = "$uid" ]; then
        if [ "$2" = remove ]; then ipcrm $flag "$id" 2>/dev/null; else left=1; fi
      fi
    done < "/proc/sysvipc/$1"
  } 2>/dev/null
}
"""
_REMOVE_UID_FILES_SCRIPT = (
    'uid=$1; paths="/tmp /dev/shm /dev/mqueue"; '
    + _IPC_FUNCTION
    + "for k in shm msg sem; do ipc $k remove; done; "
    'find $paths -xdev -mindepth 1 -user "$uid" -delete 2>/dev/null; '
    'left=$(find $paths -xdev -mindepth 1 -user "$uid" 2>/dev/null | head -n 1); '
    "for k in shm msg sem; do ipc $k count; done; "
    '[ -z "$left" ]'
)
# Run as the sandbox user after a runner restart: every pool uid (args $1..$2)
# that owns a process, a file or a SysV object in this sandbox, one per line.
_FIND_POOL_UIDS_SCRIPT = r"""
lo=$1; hi=$2
{
  for p in /proc/[0-9]*; do
    {
      while read -r k v _; do [ "$k" = Uid: ] && { echo "$v"; break; }; done < "$p/status"
    } 2>/dev/null
  done
  find /tmp /dev/shm /dev/mqueue -xdev -mindepth 1 -printf '%U\n' 2>/dev/null
  for k in shm msg sem; do
    { while read -r key id perms f4 f5 f6 f7 f8 f9 f10 _; do
      case $id in ''|*[!0-9]*) continue;; esac
      if [ "$k" = sem ]; then echo "$f5"; echo "$f7"; else echo "$f8"; echo "$f10"; fi
    done < "/proc/sysvipc/$k"; } 2>/dev/null
  done
} | while read -r u; do
  case $u in ''|*[!0-9]*) continue;; esac
  [ "$u" -ge "$lo" ] && [ "$u" -le "$hi" ] && echo "$u"
done | sort -u
"""


@dataclass(frozen=True)
class CallRun:
    """What one call's command did: `completed` (any exit code), `timeout` or
    `output_limit` (the wait ended; the processes are the caller's to stop)."""

    outcome: str
    exit_code: int | None
    stdout: str
    stderr: str


# Commands in flight per sandbox (container id -> COLLHIVE_EXEC_ID markers), so
# a reaper spares the commands other callers are running. One runner process
# owns its sandboxes, so a module-level registry is the whole picture.
_IN_FLIGHT: dict[str, set[str]] = {}

# One reaper at a time per sandbox, and no new command starts while it runs:
# a command started after the reaper took its snapshot of what is in flight
# would carry a marker it does not spare, and count as a survivor.
_REAPING: dict[str, asyncio.Lock] = {}


def _reap_lock(container_id: str) -> asyncio.Lock:
    return _REAPING.setdefault(container_id, asyncio.Lock())


# One bounded chunk of a regular file, base64 on stdout. The checks run in
# the same command, right before the read; their exit codes map to the
# protocol's builtin file errors (`_FILE_ERRORS`). A FIFO or device is
# refused before anything opens it. 1 MiB per command (32 per 32 MiB file),
# under the read's own output cap, not the per-tool one.
_READ_CHUNK_BYTES = 1024 * 1024
_READ_CHUNK_OUTPUT_BYTES = _READ_CHUNK_BYTES * 4 // 3 + 64 * 1024
_READ_CHUNK_SCRIPT = (
    'p=$1; test -e "$p" || exit 102; test -d "$p" && exit 121; '
    'test -f "$p" || exit 122; test -r "$p" || exit 113; '
    f'dd if="$p" bs={_READ_CHUNK_BYTES} skip="$2" count=1 2>/dev/null | base64'
)

# A whole file from stdin, in one command ($1 the resolved target, $2 the
# byte count, $3 a unique suffix). The parent checks are pydantic-ai's own
# (`_SHELL_CHECK_PARENTS`, so the errors match its shell filesystem); the
# content lands in a temporary file beside the target (a copy of it first,
# so its mode is kept) and replaces it only if every byte arrived.
_EXIT_SHORT_WRITE = 118
_FEED_CHUNK_BYTES = 256 * 1024
_WRITE_SCRIPT = (
    # Every refusal drains stdin first (`fail`), so the runner's feed never
    # blocks on a full pipe to a command that has stopped reading.
    'fail() { cat >/dev/null; exit "$1"; }; '
    "dest=$1; size=$2; "
    'test -d "$dest" && fail 121; '
    'if test -e "$dest"; then test -f "$dest" || fail 122; test -w "$dest" || fail 113; fi; '
    'dir=${dest%/*}; [ -n "$dir" ] || dir=/; '
    # pydantic-ai's parent checks `exit`; run them in a subshell to drain too.
    f"(parent=$dir; {_SHELL_CHECK_PARENTS}:) || fail $?; "
    'mkdir -p "$dir" || fail 113; '
    'tmp="$dir/.collhive-write-$3.tmp"; trap \'rm -f "$tmp"\' EXIT; '
    'if test -f "$dest"; then cp "$dest" "$tmp" || fail 113; fi; '
    'cat > "$tmp" || fail 1; '
    f'[ "$(wc -c < "$tmp")" -eq "$size" ] || exit {_EXIT_SHORT_WRITE}; '
    # An optional fourth argument is the file's mode (444 or 555: a service's helper files).
    '[ -z "$4" ] || chmod "$4" "$tmp" || exit 1; '
    'mv -f "$tmp" "$dest" || exit 1; trap - EXIT'
)


# The regular files directly in a directory ($1), one line each:
# `<base64 of the name> <size> <mtime>`, at most $2 + 1 lines. `find -type f`
# without `-L` never reports a symlink (it is type `l`), so links are
# skipped; subdirectories and special files likewise. Names travel base64
# so a newline or a space in one cannot break the format. An in-flight
# write's temporary file (`_WRITE_SCRIPT`) is not listed. Exit 102 when the
# directory does not exist, 120 when it is not a directory.
_LIST_SCRIPT = (
    'd=$1; test -e "$d" || exit 102; test -d "$d" || exit 120; '
    'find "$d" -mindepth 1 -maxdepth 1 -type f ! -name ".collhive-write-*" -exec sh -c \'for f; do '
    'n=$(printf "%s" "${f##*/}" | base64 | tr -d "\\n"); '
    's=$(wc -c < "$f" | tr -d " "); '
    't=$(date -r "$f" +%s 2>/dev/null || echo 0); '
    'printf "%s %s %s\\n" "$n" "$s" "$t"; done\' sh {} + | head -n "$(( $2 + 1 ))"'
)


# The View page's process list. A fixed script, never built from
# any input. Per process it reads `/proc/<pid>/stat` (numbers; the kernel's
# `comm` is cut off before anything is printed, because a process sets its own
# `comm` freely: `prctl`, or the name of the script it was started as) and
# `readlink /proc/<pid>/exe`. It prints the exe's base name ONLY when the exe
# lies under one of the image's system directories (`/usr`, `/bin`, `/sbin`,
# `/lib`, `/lib64`, `/opt`: root-owned, the sandbox user cannot create a file
# there) and the name is plain (letters, digits, `._+-`); anything else,
# `/work` and `/tmp` included, prints `-`, which the runner shows as
# SANDBOX_WORKSPACE_PROGRAM_LABEL. So no name chosen by a user can reach the
# output, and no value from the process (command line, environment, working
# directory, descriptors) is read.
_PROCESS_SCRIPT = (
    "read -r up _ < /proc/uptime; printf 'U %s\\n' \"$up\"; printf 'S %s\\n' \"$$\"; "
    'for f in /proc/[0-9]*/stat; do { read -r l < "$f"; } 2>/dev/null || continue; '
    'p=${f#/proc/}; p=${p%/stat}; t=$(readlink "/proc/$p/exe" 2>/dev/null); '
    'case "$t" in /usr/*|/bin/*|/sbin/*|/lib/*|/lib64/*|/opt/*) b=${t##*/}; '
    "case \"$b\" in *[!A-Za-z0-9._+-]*|'') b=-;; esac;; *) b=-;; esac; "
    'printf \'P %s %s %s\\n\' "$p" "$b" "${l##*) }"; done'
)
# The workspace's disk use: `df -Pk <work dir>` ($1 is the runner's own
# constant, never a caller's value).
_DISK_SCRIPT = 'df -Pk "$1"'
# Linux's USER_HZ (clock ticks per second in /proc/<pid>/stat) and page size:
# fixed on every platform CollHive's sandboxes run on.
_CLOCK_TICKS_PER_SECOND = 100
_PAGE_BYTES = 4096
_PLAIN_PROGRAM_NAME = re.compile(r"[A-Za-z0-9._+-]{1,64}")
_PROCESS_LINE = re.compile(r"^P (\d+) (\S+) (\S) (.*)$")


@dataclass(frozen=True)
class SandboxProcess:
    pid: int
    name: str
    running_seconds: float
    cpu_percent: float
    memory_bytes: int


def _program_name(raw: str) -> str:
    """The script's exe label: a plain system program name, or the fixed
    workspace label (`-`, or anything that is not a plain name)."""
    if raw == "-" or not _PLAIN_PROGRAM_NAME.fullmatch(raw):
        return SANDBOX_WORKSPACE_PROGRAM_LABEL
    return raw


def parse_process_list(output: str, limit: int) -> tuple[list[SandboxProcess], bool]:
    """The processes in the `_PROCESS_SCRIPT` *output*, oldest first, at most
    *limit*, and whether there were more. Skips the script's own process,
    zombies and any line that does not parse. Only the program name and the
    numbers of a `stat` line are kept."""
    uptime = 0.0
    own_pid = -1
    found: list[tuple[float, SandboxProcess]] = []
    for line in output.splitlines():
        if line.startswith("U "):
            try:
                uptime = float(line[2:])
            except ValueError:
                pass
            continue
        if line.startswith("S "):
            own_pid = int(line[2:]) if line[2:].isdigit() else -1
            continue
        match = _PROCESS_LINE.match(line)
        if match is None:
            continue
        pid, exe, state, rest = int(match.group(1)), match.group(2), match.group(3), match.group(4)
        fields = rest.split()
        # After the state: ppid(0) ... utime(10) stime(11) ... starttime(18) vsize(19) rss(20)
        if len(fields) < 21 or not all(
            fields[i].lstrip("-").isdigit() for i in (0, 10, 11, 18, 20)
        ):
            continue
        if state == "Z" or pid == own_pid or int(fields[0]) == own_pid:
            continue
        start = int(fields[18]) / _CLOCK_TICKS_PER_SECOND
        running = max(uptime - start, 0.0)
        cpu_seconds = (int(fields[10]) + int(fields[11])) / _CLOCK_TICKS_PER_SECOND
        cpu = cpu_seconds / running * 100 if running > 0.01 else 0.0
        found.append(
            (
                start,
                SandboxProcess(
                    pid=pid,
                    name=_program_name(exe),
                    running_seconds=round(running, 1),
                    cpu_percent=round(max(cpu, 0.0), 1),
                    memory_bytes=max(int(fields[20]), 0) * _PAGE_BYTES,
                ),
            )
        )
    found.sort(key=lambda item: (item[0], item[1].pid))
    return [p for _, p in found[:limit]], len(found) > limit


def parse_disk_usage(output: str) -> tuple[int, int] | None:
    """`(used_bytes, total_bytes)` from `df -Pk` output, or None."""
    lines = [ln for ln in output.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    parts = lines[-1].split()
    if len(parts) < 6 or not parts[1].isdigit() or not parts[2].isdigit():
        return None
    return int(parts[2]) * 1024, int(parts[1]) * 1024


class WorkspaceFileTooLargeError(WorkspaceError):
    """A read passed its size cap and was abandoned."""


def _not_regular(path: str) -> OSError:
    return OSError(f"not a regular file: {path!r}")


_FILE_ERRORS = {
    102: FileNotFoundError,
    113: PermissionError,
    120: NotADirectoryError,
    121: IsADirectoryError,
    122: _not_regular,
}

_STDOUT = 1
_STDERR = 2

__all__ = (
    "PROVIDER",
    "ContainerSpec",
    "DockerError",
    "DockerHandle",
    "DockerUnavailableError",
    "SandboxDestroyedError",
    "SandboxEgress",
    "SandboxImageMissingError",
    "StdinHalfCloseUnsupportedError",
    "SandboxProcess",
    "WorkspaceFileTooLargeError",
    "DockerWorkspaceBackend",
    "CallRun",
    "build_container_create_body",
    "container_data",
    "open_build",
    "parse_disk_usage",
    "parse_process_list",
)


@asynccontextmanager
async def open_build(
    docker: Any,
    *,
    context: bytes,
    tag: str,
    labels: Mapping[str, str],
    network_mode: str,
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    """`POST /build` from an in-memory tar *context*, yielding its JSON
    progress lines; the HTTP response is CLOSED on exit, whatever ends the
    block — a finished build, an in-band error, a timeout or a cancellation.

    Why not `docker.images.build(stream=True)`:
    aiodocker's streamed build never closes its response when the consumer
    stops early, so the daemon kept building after our timeout and tagged
    the image later. Closing the connection is what makes the daemon cancel
    the build. aiodocker's own request path (`_do_query`, which `images.build`
    itself calls) is reused, with the same parameters it sends; it is private
    in aiodocker, and the hash-pinned lock means it only changes on a
    deliberate upgrade (`backend/tests/unit/test_sandbox_runner_images.py`
    pins the call). An in-band error raises `DockerStreamError` (aiodocker's
    `json_stream_stream`).
    """
    params = {
        "t": tag,
        "rm": True,
        "forcerm": True,
        # Every build installs the packages afresh: an explicit rebuild
        # means "the current packages", never a cached layer.
        "nocache": True,
        "pull": False,
        "q": False,
        "labels": json.dumps(dict(labels)),
        "networkmode": network_mode,
    }
    response = await docker._do_query(
        "build",
        "POST",
        params=params,
        headers={"content-type": "application/x-tar", "Content-Encoding": "identity"},
        data=context,
        timeout=aiohttp.ClientTimeout(),
    )
    try:
        yield json_stream_stream(response)
    finally:
        response.close()


def container_data(container: Any) -> Mapping[str, Any]:
    """The raw API dict behind an aiodocker container object (a list summary
    or an inspect) — the one place the runner reads aiodocker's internals."""
    return container._container


# --- the container create body -------------------------------------------------


_SANDBOX_NETWORK_KEY = re.compile(r"^[0-9a-f]{32}$")
_EGRESS_PROXY_URL = re.compile(rf"^http://{re.escape(EGRESS_PROXY_ALIAS)}:[1-9][0-9]{{0,4}}$")


@dataclass(frozen=True)
class SandboxEgress:
    """An internet-enabled sandbox's network (egress):
    the internal per-sandbox network the runner created for it
    (`collhive-sandbox-<key>`, `backend/sandbox_runner/egress.py`) and the
    egress proxy's URL on that network. Nothing else: the builder below
    refuses any other network name or proxy URL, so this can never name
    `host`, `bridge`, another container's namespace or an outside proxy."""

    key: str
    proxy_url: str

    @property
    def network(self) -> str:
        return f"{ENVIRONMENT_SANDBOX_NETWORK_NAME_PREFIX}{self.key}"


@dataclass(frozen=True)
class ContainerSpec:
    """What one sandbox container is created from: its image and identity,
    the OCI runtime, its lease (seconds; `created_at` is epoch seconds) and,
    for an internet-enabled sandbox, its egress network. Nothing here can
    express a container setting — the create body below decides every one
    of them."""

    image: str
    environment_id: str
    session_id: str
    definition_hash: str
    runtime: str
    idle_ttl: int
    max_lifetime: int
    created_at: int
    egress: SandboxEgress | None = None
    # Set for a SERVICE's sandbox, the cap on its concurrent
    # calls. Service mode: `/work` is 0755 (call uids read the code, never
    # change it), the pids limit leaves room for every call's `nproc`, the
    # cap is a label, and no `HTTP_PROXY` is set (proxychains routes the
    # sockets; a proxy variable would send the proxy's own name through it).
    service_max_concurrent_calls: int | None = None
    # A service's own memory limit (MiB); None is the default.
    service_memory_mib: int | None = None
    # A service's threads per call; None is the default, 64.
    service_call_nproc: int | None = None
    # The runner that owns the sandbox (label `collhive.runner_id`).
    runner_id: str = DEFAULT_SANDBOX_RUNNER_ID
    # The sandbox's size: CPUs for any sandbox, and for an environment's
    # also the memory (MiB) and the `/work` tmpfs (MiB). The defaults are today's size, so a spec
    # that sets none builds the body it always did. A service's memory is `service_memory_mib`.
    cpus: int = DEFAULT_SANDBOX_CPUS
    memory_mib: int = DEFAULT_SANDBOX_MEMORY_MIB
    work_mib: int = DEFAULT_SANDBOX_WORK_MIB
    # The GPU this sandbox is handed: one verified device the runner picked.
    # None, the default, builds the body it always did.
    gpu: GpuDevice | None = None
    # A service's persistent data folder: the SERVICE's id, whose named volume is mounted at
    # `/data` (`service_data`). None, the default, builds the body it always did (no mount).
    service_data_id: str | None = None
    # The folder's size limit (MB) the sandbox was created under, kept on its label so the sweep
    # can judge its usage; and whether it is mounted READ-ONLY because it was full (see
    # `service_data`). A mount cannot change once the container exists: a sandbox is recycled.
    service_data_size_mb: int | None = None
    service_data_readonly: bool = False
    # A caller that needs the folder writable even when it is over its limit (a `forget_user`
    # hook call): it decides `service_data_readonly` at create, never read after.
    service_data_unlock: bool = False
    # A service's daemons: how many, and the memory (MiB) and processes they add on top of the
    # container's own limits (the calls' share is computed from `service_memory_mib` and
    # `service_call_nproc`, which these never change). All zero builds the body it always did.
    service_daemon_count: int = 0
    service_daemon_memory_mib: int = 0
    service_daemon_processes: int = 0
    # The calls and daemons get the egress proxy's HTTPS_PROXY (a label, read back on adoption).
    service_proxy_env: bool = False
    # A WORKSPACE's daemons: each one's compact JSON definition and the uid it runs as (both kept
    # in labels so a restarted runner can supervise them again). They are counted INSIDE the
    # sandbox's own memory and processes, so no limit changes; `/work` becomes group-shared with
    # them. Empty builds the body a sandbox without daemons always had.
    daemon_defs: tuple[str, ...] = ()
    daemon_uids: tuple[int, ...] = ()
    # The create carried daemon stdin: only this marker is labelled, never the value.
    daemon_stdin: bool = False


# --- a service's persistent data folder (the runner side is `service_data`) -------------


def service_data_volume_name(service_id: str) -> str:
    """The Docker volume holding *service_id*'s data."""
    return f"{SERVICE_DATA_VOLUME_PREFIX}{service_id}"


def service_data_labels(service_id: str, runner_id: str) -> dict[str, str]:
    return {
        ENVIRONMENT_LABEL_MANAGED: "true",
        ENVIRONMENT_LABEL_RUNNER_ID: runner_id,
        SERVICE_DATA_LABEL_SERVICE_ID: service_id,
    }


def service_data_mount(
    service_id: str, runner_id: str, *, read_only: bool = False
) -> dict[str, Any]:
    """The ONE mount of a service sandbox with a data folder: the service's named volume, at
    `SERVICE_DATA_DIR`, read-write unless the folder is full (*read_only*). `NoCopy` keeps the
    image's own `/data` (if it has one) out of the volume."""
    return {
        "Type": "volume",
        "Source": service_data_volume_name(service_id),
        "Target": SERVICE_DATA_DIR,
        "ReadOnly": read_only,
        "VolumeOptions": {
            "NoCopy": True,
            "Labels": service_data_labels(service_id, runner_id),
        },
    }


def build_container_create_body(spec: ContainerSpec) -> dict[str, Any]:
    """The `POST /containers/create` body for a sandbox.

    The ONE place the hardening is set, on every
    create — the runner's API takes only a `ContainerSpec`'s identity and
    lease, never a container setting: a non-root user, every capability dropped, `no-new-privileges`
    with Docker's default seccomp profile (no `seccomp=` override), a
    read-only root filesystem with tmpfs `/work` and `/tmp`, CPU, memory
    (no swap) and pids limits, no network, the configured OCI runtime, an
    init process to reap orphans, and the CollHive labels (identity + lease). It NEVER sets
    `Privileged`, binds, mounts, devices, added capabilities, published
    ports or a host namespace — `backend/tests/unit/
    test_docker_workspace_backend.py` asserts every field and that none of
    those keys is present. One exception is a service's persistent data folder
    (`spec.service_data_id`): ONE named-volume mount at `/data`, the `GroupAdd` its files
    are shared through, and a label; never a bind. The other is a GPU: a spec
    carrying a verified `GpuDevice` adds that one GPU's vendor mechanism
    (`gpus.gpu_host_config`: an NVIDIA device request, or AMD's `/dev/kfd`, one
    render node and the groups to open them) and a label, and nothing else.

    Network (egress): `NetworkMode: none`, unless the
    spec carries a `SandboxEgress` — then the sandbox joins its own
    internal network (whose only other member is the egress proxy), gets
    `HTTP_PROXY`/`HTTPS_PROXY` (both cases) pointing at the proxy and an
    empty `NO_PROXY`, and the label naming that network's key. Without
    egress the body is exactly what it was before egress existed.
    """
    if spec.runtime not in ENVIRONMENT_RUNTIMES:
        raise ValueError(f"runtime {spec.runtime!r} is not one of {list(ENVIRONMENT_RUNTIMES)}")
    if not 0 < spec.idle_ttl <= spec.max_lifetime:
        raise ValueError("a sandbox needs 0 < idle_ttl <= max_lifetime")
    for field, value in (
        ("image", spec.image),
        ("environment_id", spec.environment_id),
        ("session_id", spec.session_id),
        ("definition_hash", spec.definition_hash),
        ("runner_id", spec.runner_id),
    ):
        if not value or not value.strip():
            raise ValueError(f"a sandbox needs a non-empty {field}")
    service = spec.service_max_concurrent_calls
    if service is not None and service < 1:
        raise ValueError("a service sandbox allows at least one concurrent call")
    if spec.service_daemon_count and service is None:
        raise ValueError("only a service sandbox has daemons")
    if spec.daemon_defs and service is not None:
        raise ValueError("a service's daemons are its own, not a workspace's")
    if len(spec.daemon_defs) != len(spec.daemon_uids):
        raise ValueError("a workspace daemon has exactly one uid")
    if service is not None and (
        spec.memory_mib != DEFAULT_SANDBOX_MEMORY_MIB or spec.work_mib != DEFAULT_SANDBOX_WORK_MIB
    ):
        raise ValueError("a service sandbox takes its memory from service_memory_mib")
    for field, value, low, high in (
        ("cpus", spec.cpus, SANDBOX_CPUS_MIN, SANDBOX_CPUS_MAX),
        ("memory_mib", spec.memory_mib, SANDBOX_MEMORY_MIB_MIN, SANDBOX_MEMORY_MIB_MAX),
        ("work_mib", spec.work_mib, SANDBOX_WORK_MIB_MIN, SANDBOX_WORK_MIB_MAX),
    ):
        if not low <= value <= high:
            raise ValueError(f"a sandbox's {field} must be between {low} and {high}, got {value}")
    user = f"{ENVIRONMENT_CONTAINER_UID}:{ENVIRONMENT_CONTAINER_GID}"
    body = {
        "Image": spec.image,
        # Keep the container alive doing nothing; every command is an exec.
        "Entrypoint": ["sleep"],
        "Cmd": ["infinity"],
        "User": user,
        "WorkingDir": ENVIRONMENT_WORK_DIR,
        "Env": [f"HOME={ENVIRONMENT_WORK_DIR}", "TMPDIR=/tmp"],
        "AttachStdin": False,
        "AttachStdout": False,
        "AttachStderr": False,
        "OpenStdin": False,
        "Tty": False,
        "Labels": {
            ENVIRONMENT_LABEL_MANAGED: "true",
            ENVIRONMENT_LABEL_RUNNER_ID: spec.runner_id,
            ENVIRONMENT_LABEL_ENVIRONMENT_ID: spec.environment_id,
            ENVIRONMENT_LABEL_SESSION_ID: spec.session_id,
            ENVIRONMENT_LABEL_DEFINITION_HASH: spec.definition_hash,
            ENVIRONMENT_LABEL_IDLE_TTL: str(spec.idle_ttl),
            ENVIRONMENT_LABEL_MAX_LIFETIME: str(spec.max_lifetime),
            ENVIRONMENT_LABEL_CREATED_AT: str(spec.created_at),
        },
        "HostConfig": {
            "NetworkMode": "none",
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "ReadonlyRootfs": True,
            "Tmpfs": {
                ENVIRONMENT_WORK_DIR: (
                    f"rw,exec,nosuid,nodev,size={spec.work_mib * _MIB},"
                    f"uid={ENVIRONMENT_CONTAINER_UID},gid={ENVIRONMENT_CONTAINER_GID},"
                    f"mode={'0755' if service is not None else '0700'}"
                ),
                # exec, like /work: pip/node builds run helpers from TMPDIR, and
                # noexec here would add nothing while /work is exec anyway.
                "/tmp": f"rw,exec,nosuid,nodev,size={ENVIRONMENT_TMP_TMPFS_BYTES},mode=1777",
            },
            "ShmSize": ENVIRONMENT_CONTAINER_SHM_BYTES,
            "NanoCpus": spec.cpus * _NANO_CPUS_PER_CPU,
            "Memory": spec.memory_mib * _MIB,
            "MemorySwap": spec.memory_mib * _MIB,
            "PidsLimit": ENVIRONMENT_CONTAINER_PIDS_LIMIT,
            "Runtime": spec.runtime,
            "Init": True,
            "RestartPolicy": {"Name": "no"},
            # Deliberately private (not the daemon default, which is `host`
            # on cgroup v1 hosts): the sandbox sees only its own cgroup.
            "CgroupnsMode": "private",
            # No container log at all: the sandbox's own stdout (PID 1's fds
            # are writable by the same uid) must never fill the host's disk.
            "LogConfig": {"Type": "none", "Config": {}},
        },
    }
    if spec.daemon_defs:
        # The daemons share `/work` with the commands through one group: group-writable and
        # setgid (what either writes is the group's), held by every exec as a supplementary
        # group (`GroupAdd`). Only here: a sandbox without daemons keeps its private 0700 /work.
        body["HostConfig"]["Tmpfs"][ENVIRONMENT_WORK_DIR] = (
            f"rw,exec,nosuid,nodev,size={spec.work_mib * _MIB},"
            f"uid={ENVIRONMENT_CONTAINER_UID},gid={WORKSPACE_DAEMON_WORK_GID},mode=2770"
        )
        body["HostConfig"]["GroupAdd"] = [str(WORKSPACE_DAEMON_WORK_GID)]
        body["Labels"][ENVIRONMENT_LABEL_DAEMONS] = str(len(spec.daemon_defs))
        body["Labels"][ENVIRONMENT_LABEL_DAEMON_UIDS] = ",".join(str(u) for u in spec.daemon_uids)
        if spec.daemon_stdin:
            body["Labels"][ENVIRONMENT_LABEL_DAEMON_STDIN] = "1"
        for index, definition in enumerate(spec.daemon_defs):
            if len(definition.encode()) > WORKSPACE_DAEMON_MAX_JSON_BYTES:
                raise ValueError("a daemon's definition is too large for its label")
            body["Labels"][f"{ENVIRONMENT_LABEL_DAEMON_PREFIX}{index}"] = definition
    if service is not None:
        body["Labels"][ENVIRONMENT_LABEL_SERVICE_MAX_CALLS] = str(service)
        memory_mib = spec.service_memory_mib or DEFAULT_SERVICE_MEMORY_MIB
        body["Labels"][ENVIRONMENT_LABEL_SERVICE_MEMORY_MIB] = str(memory_mib)
        body["HostConfig"]["Memory"] = body["HostConfig"]["MemorySwap"] = memory_mib * 1024 * 1024
        call_nproc = spec.service_call_nproc or DEFAULT_SERVICE_CALL_NPROC
        body["Labels"][ENVIRONMENT_LABEL_SERVICE_CALL_NPROC] = str(call_nproc)
        body["HostConfig"]["PidsLimit"] = SERVICE_SANDBOX_PIDS_BASE + service * call_nproc
        if spec.service_proxy_env:
            body["Labels"][ENVIRONMENT_LABEL_SERVICE_PROXY_ENV] = "1"
        if spec.service_daemon_count:
            # The daemons' own memory and processes, added on top: the label the calls' memory
            # share is read from keeps the service's own number.
            total = (memory_mib + spec.service_daemon_memory_mib) * _MIB
            body["HostConfig"]["Memory"] = body["HostConfig"]["MemorySwap"] = total
            body["HostConfig"]["PidsLimit"] += spec.service_daemon_processes
            body["Labels"][ENVIRONMENT_LABEL_SERVICE_DAEMONS] = str(spec.service_daemon_count)
        # Smaller tmpfs than an environment's: they count against the container's
        # memory, which the per-call data limit is computed net of.
        body["HostConfig"]["Tmpfs"]["/tmp"] = (
            f"rw,exec,nosuid,nodev,size={SERVICE_TMP_TMPFS_BYTES},mode=1777"
        )
        body["HostConfig"]["ShmSize"] = SERVICE_SHM_BYTES
        # A SysV shared-memory segment is destroyed when its last user detaches
        # (the IPC namespace is the container's own), never left behind.
        body["HostConfig"]["Sysctls"] = {"kernel.shm_rmid_forced": "1"}
    if spec.service_data_id is not None:
        if service is None:
            raise ValueError("only a service sandbox has a data folder")
        # The ONE mount a sandbox may have (see the module `service_data`): the service's own
        # named volume, and the group its files are shared through. Docker applies `GroupAdd`
        # to every exec that names a user, so each call's uid holds the group too.
        body["Labels"][SERVICE_DATA_LABEL_SERVICE_ID] = spec.service_data_id
        body["HostConfig"]["Mounts"] = [
            service_data_mount(
                spec.service_data_id, spec.runner_id, read_only=spec.service_data_readonly
            )
        ]
        if spec.service_data_size_mb is not None:
            body["Labels"][SERVICE_DATA_LABEL_SIZE_MB] = str(spec.service_data_size_mb)
        if spec.service_data_readonly:
            body["Labels"][SERVICE_DATA_LABEL_READONLY] = "1"
        if spec.service_data_unlock:
            body["Labels"][SERVICE_DATA_LABEL_UNLOCKED] = "1"
        body["HostConfig"]["GroupAdd"] = [str(SERVICE_DATA_GID)]
    if spec.gpu is not None:
        # The vendor's mechanism for ONE GPU, a label naming it, and nothing else
        # of the hardening changes. Never under gVisor (its GPU support is experimental), and
        # never for a service (a warm container is shared between employees' calls).
        if spec.runtime != "runc":
            raise ValueError("a GPU sandbox runs under runc only")
        if service is not None:
            raise ValueError("a service sandbox gets no GPU")
        body["Labels"][ENVIRONMENT_LABEL_GPU] = spec.gpu.id
        body["HostConfig"].update(gpu_host_config(spec.gpu))
    if spec.egress is not None:
        egress = spec.egress
        if not _SANDBOX_NETWORK_KEY.fullmatch(egress.key):
            raise ValueError("a sandbox network key is 32 lowercase hex characters")
        if not _EGRESS_PROXY_URL.fullmatch(egress.proxy_url):
            raise ValueError(f"the egress proxy URL must be http://{EGRESS_PROXY_ALIAS}:<port>")
        if service is None:
            body["Env"] = [
                *body["Env"],
                f"HTTP_PROXY={egress.proxy_url}",
                f"HTTPS_PROXY={egress.proxy_url}",
                f"http_proxy={egress.proxy_url}",
                f"https_proxy={egress.proxy_url}",
                "NO_PROXY=",
                "no_proxy=",
            ]
        body["Labels"][ENVIRONMENT_LABEL_SANDBOX_NETWORK] = egress.key
        body["HostConfig"]["NetworkMode"] = egress.network
    return body


# --- the Docker connection ---------------------------------------------------------


class SandboxDestroyedError(WorkspaceUnavailableError):
    """A force-stopped command could not be cleaned up (the reaper failed or
    something survived it), so the whole sandbox was destroyed. Carries the
    command's output so far; the next call on the sandbox is "gone"."""

    def __init__(self, message: str, *, stdout: str = "", stderr: str = "") -> None:
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


class StdinHalfCloseUnsupportedError(WorkspaceError):
    """The Docker connection cannot half-close an exec's stdin."""


class SandboxImageMissingError(WorkspaceError):
    """The sandbox's image is not on the Docker host (never built, or
    removed by the unused-image prune): the caller rebuilds and retries."""


class DockerUnavailableError(WorkspaceError):
    """The runner cannot reach a Docker daemon."""


class DockerHandle:
    """The runner's one Docker client, opened on first use, closed at shutdown."""

    def __init__(self, url: str | None) -> None:
        # None: aiodocker's own discovery (Docker context, then local socket).
        self._url = url
        self._docker: aiodocker.Docker | None = None

    def client(self) -> aiodocker.Docker:
        if self._docker is None:
            try:
                self._docker = aiodocker.Docker(url=self._url)
            except (AssertionError, ValueError, OSError, DockerError) as exc:
                # aiodocker asserts when discovery finds no daemon at all.
                raise DockerUnavailableError(
                    "No Docker daemon is configured or discoverable (set DOCKER_HOST)."
                ) from exc
        return self._docker

    async def reachable(self) -> bool:
        """Whether the daemon answers a version ping within the bound."""
        try:
            docker = self.client()
            async with asyncio.timeout(DOCKER_PING_TIMEOUT_SECONDS):
                await docker.version()
        except (DockerUnavailableError, DockerError, aiohttp.ClientError, OSError, TimeoutError):
            return False
        return True

    async def swap_limit_supported(self) -> bool | None:
        """Whether the daemon can enforce a swap limit (``docker info``'s
        ``SwapLimit``); None when it cannot be told."""
        try:
            docker = self.client()
            async with asyncio.timeout(DOCKER_PING_TIMEOUT_SECONDS):
                info = await docker.system.info()
        except (DockerUnavailableError, DockerError, aiohttp.ClientError, OSError, TimeoutError):
            return None
        value = info.get("SwapLimit") if isinstance(info, Mapping) else None
        return value if isinstance(value, bool) else None

    async def host_capacity(self) -> tuple[int | None, int | None]:
        """The daemon host's ``(CPUs, memory in MiB)`` from ``docker info`` (``NCPU`` and
        ``MemTotal``), None for what it did not say or when it cannot be asked (shown on
        the admin page, never enforced)."""
        try:
            docker = self.client()
            async with asyncio.timeout(DOCKER_PING_TIMEOUT_SECONDS):
                info = await docker.system.info()
        except (DockerUnavailableError, DockerError, aiohttp.ClientError, OSError, TimeoutError):
            return None, None
        if not isinstance(info, Mapping):
            return None, None
        cpus, memory = info.get("NCPU"), info.get("MemTotal")
        return (
            cpus if isinstance(cpus, int) and cpus > 0 else None,
            memory // _MIB if isinstance(memory, int) and memory >= _MIB else None,
        )

    async def aclose(self) -> None:
        if self._docker is not None:
            docker, self._docker = self._docker, None
            await docker.close()


# --- the workspace backend ----------------------------------------------------------


class _OutputLimitReached(Exception):
    pass


class _Output:
    """stdout/stderr, counted together against the cap while they arrive."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.total = 0
        self.stdout = bytearray()
        self.stderr = bytearray()

    def add(self, stream: int, data: bytes) -> None:
        target = self.stderr if stream == _STDERR else self.stdout
        room = self.limit - self.total
        if len(data) > room:
            target.extend(data[:room])
            self.total = self.limit
            raise _OutputLimitReached
        target.extend(data)
        self.total += len(data)

    def text(self) -> tuple[str, str]:
        # The protocol: undecodable bytes become U+FFFD, never dropped.
        return (
            self.stdout.decode("utf-8", errors="replace"),
            self.stderr.decode("utf-8", errors="replace"),
        )


def _argv(command: WorkspaceCommand, shell: bool) -> list[str]:
    if shell:
        if not isinstance(command, str):
            raise TypeError("shell=True needs the command as one string")
        return ["/bin/sh", "-c", command]
    if isinstance(command, str):
        raise TypeError("a string command needs shell=True; pass an argv sequence instead")
    argv = list(command)
    if not argv:
        raise ValueError("command must not be empty")
    if not all(isinstance(item, str) for item in argv):
        raise TypeError("every argv item must be a string")
    return argv


def _gone(exc: DockerError) -> WorkspaceUnavailableError:
    return WorkspaceUnavailableError(f"the sandbox is gone: {exc.message}")


def _unavailable(exc: DockerError) -> bool:
    # 404: the container (or the exec) is gone; 409: it is not running.
    return exc.status in (404, 409)


class ChannelOutputLimitError(Exception):
    """A line longer than the channel's bound."""


class ProcessChannel:
    """A framed channel to one long-lived exec: `send_line` writes one
    line to its stdin, `read_line` returns the next line of its stdout (without the newline),
    `None` once the process has closed its output. stderr is read into a bounded tail, never
    mixed into the frames. A background task reads the stream, so output that arrives while
    nobody waits (a process dying while idle) is noticed (`closed`).

    Generic: it knows nothing of what the process speaks, only that a frame is a line and
    that a frame longer than *max_line_bytes* is refused."""

    def __init__(self, execution: Any, *, max_line_bytes: int) -> None:
        self._execution = execution
        self._max_line = max_line_bytes
        self._stream: Any = None
        self._reader: asyncio.Task | None = None
        self._buffer = bytearray()
        self._stderr = bytearray()
        self._eof = False
        self._overflow = False
        self._changed = asyncio.Event()

    async def open(self) -> None:
        self._stream = self._execution.start(detach=False)
        await self._stream._init()  # noqa: SLF001 - connects the upgraded stream now
        self._reader = asyncio.ensure_future(self._read_all())

    async def _read_all(self) -> None:
        try:
            while True:
                try:
                    message = await self._stream.read_out()
                except (aiohttp.ClientError, ConnectionError, OSError, RuntimeError):
                    return
                if message is None:
                    return
                if message.stream == _STDERR:
                    self._stderr.extend(message.data)
                    del self._stderr[:-SERVICE_CALL_STDERR_MAX_BYTES]
                else:
                    self._buffer.extend(message.data)
                    # One answer is at most a line (plus its newline): more than that
                    # unread - one huge line, or many short ones written while nobody
                    # asked - is a process misbehaving, and reading on would hold it all.
                    if len(self._buffer) > self._max_line + 1:
                        self._overflow = True
                        return
                self._changed.set()
        finally:
            self._eof = True
            self._changed.set()

    @property
    def closed(self) -> bool:
        """The process has closed its output (it exited, or was killed)."""
        return self._eof

    @property
    def unread_bytes(self) -> int:
        """Stdout bytes received and not yet read as a frame."""
        return len(self._buffer)

    def stderr_tail(self) -> str:
        return bytes(self._stderr).decode("utf-8", errors="replace")

    async def send_line(self, data: bytes) -> None:
        """Write *data* and a newline. `ConnectionError` when the process is gone."""
        if self._eof or self._stream is None:
            raise ConnectionError("the process has closed")
        try:
            for start in range(0, len(data), _FEED_CHUNK_BYTES):
                await self._stream.write_in(data[start : start + _FEED_CHUNK_BYTES])
            await self._stream.write_in(b"\n")
        except (aiohttp.ClientError, OSError, RuntimeError) as exc:
            raise ConnectionError("the process has closed") from exc

    async def read_line(self) -> bytes | None:
        """The next stdout line, or None when the process closed its output before one
        arrived. `ChannelOutputLimitError` for a line over the bound. Wait for it under the
        caller's own timeout."""
        while True:
            newline = self._buffer.find(b"\n")
            if newline != -1:
                line = bytes(self._buffer[:newline])
                del self._buffer[: newline + 1]
                if len(line) > self._max_line:
                    raise ChannelOutputLimitError
                return line
            if self._overflow:
                raise ChannelOutputLimitError
            if self._eof:
                return None
            self._changed.clear()
            # Re-check after clearing: data that arrived in between set it before.
            if b"\n" in self._buffer or self._eof or self._overflow:
                continue
            await self._changed.wait()

    async def exit_code(self) -> int | None:
        with contextlib.suppress(Exception):
            return await asyncio.wait_for(
                DockerWorkspaceBackend._wait_for_exit(self._execution),  # noqa: SLF001
                ENVIRONMENT_EXEC_GONE_RECHECK_SECONDS * 3,
            )
        return None

    async def close(self) -> None:
        """Let go of the stream (the process is stopped by the uid cleanup, not here)."""
        reader, self._reader = self._reader, None
        if reader is not None and not reader.done():
            reader.cancel()
        if reader is not None:
            await asyncio.gather(reader, return_exceptions=True)
        stream, self._stream = self._stream, None
        if stream is not None:
            with contextlib.suppress(Exception):
                await stream.close()
        self._eof = True

    def abandon(self) -> None:
        """`close` for a caller that cannot await (the sandbox is gone)."""
        reader, self._reader = self._reader, None
        if reader is not None and not reader.done():
            reader.cancel()
        stream, self._stream = self._stream, None
        self._eof = True
        if stream is not None:
            asyncio.ensure_future(self._quiet_close(stream))

    @staticmethod
    async def _quiet_close(stream: Any) -> None:
        with contextlib.suppress(Exception):
            await stream.close()


class DockerStreamRelay:
    """The relay exec of a streaming call (`stream_channel.RELAY_SCRIPT`), read in the
    background: every piece of its stdout goes to *on_data*, its end to *on_eof*. Implements
    `stream_hub.StreamRelay`. *marker* is the `COLLHIVE_EXEC_ID` a command of a shared sandbox
    user carries, so the reaper spares the relay for as long as its call is in flight."""

    def __init__(
        self,
        backend: DockerWorkspaceBackend,
        execution: Any,
        *,
        user: str,
        directory: str,
        marker: str | None,
        container_id: str,
        on_data: Callable[[bytes], float | None],
        on_eof: Callable[[], None],
    ) -> None:
        self._backend = backend
        self._execution = execution
        self._user = user
        self._directory = directory
        self._marker = marker
        self._container_id = container_id
        self._on_data = on_data
        self._on_eof = on_eof
        self._task = asyncio.ensure_future(self._read())

    async def _read(self) -> None:
        try:
            async with self._execution.start(detach=False) as stream:
                while True:
                    try:
                        message = await stream.read_out()
                    except (aiohttp.ClientError, ConnectionError, OSError, RuntimeError):
                        break
                    if message is None:
                        break
                    if message.stream != _STDERR:
                        # The pump says how long to leave the relay unread (its share of the
                        # runner's limits): its output waits in the pipe, and its writers drop.
                        # Sleep in bounded steps and ask again (an empty piece is a poll) until
                        # the debt is paid: only then is the stream read again.
                        pause = self._on_data(message.data)
                        while pause:
                            await asyncio.sleep(min(pause, STREAM_PAUSE_MAX_SECONDS))
                            pause = self._on_data(b"")
        except (DockerError, aiohttp.ClientError, OSError, RuntimeError):
            pass
        finally:
            self._on_eof()

    async def flush(self, window: int) -> None:
        await self._backend.exec_quiet_as(
            ["/bin/sh", "-c", FLUSH_SCRIPT, "sh", self._directory, str(window)], user=self._user
        )

    async def stop(self) -> None:
        """Stop the relay (it may be gone with its sandbox) and remove its directory."""
        try:
            await self._backend.exec_quiet_as(
                ["/bin/sh", "-c", STOP_SCRIPT, "sh", self._directory], user=self._user
            )
        finally:
            self.abandon()

    def abandon(self) -> None:
        if not self._task.done():
            self._task.cancel()
        if self._marker is not None:
            in_flight = _IN_FLIGHT.get(self._container_id)
            if in_flight is not None:
                in_flight.discard(self._marker)
                if not in_flight:
                    _IN_FLIGHT.pop(self._container_id, None)
            self._marker = None


class DockerWorkspaceBackend(WorkspaceBackend, SupportsCommands, SupportsFilesystem):
    """One hardened sandbox, as a pydantic-ai workspace backend.

    Built with a `ContainerSpec` it creates its container on the first
    operation; built with a `ref` it attaches to that container, raising
    `WorkspaceUnavailableError` if it is gone, stopped or not a CollHive
    sandbox. It never removes the container itself: whoever holds
    the ref does, through `destroy()` (the session lifecycle).

    Commands run as the session user in `/work`, stdin at EOF, through
    `_ARGV_WRAPPER`. Output is capped at *max_output_bytes* while it is
    read (the command is killed at the cap: `WorkspaceOutputLimitError`
    with the beginning of each stream), and a *timeout* kills it too
    (`WorkspaceTimeoutError` with the partial output).
    """

    def __init__(
        self,
        docker: aiodocker.Docker,
        *,
        max_output_bytes: int,
        spec: ContainerSpec | None = None,
        ref: WorkspaceRef | None = None,
    ) -> None:
        if (spec is None) == (ref is None):
            raise ValueError("pass exactly one of `spec` (create) or `ref` (attach)")
        if ref is not None and ref.provider != PROVIDER:
            raise ValueError(f"not a {PROVIDER} ref: {ref!r}")
        if max_output_bytes < 1:
            raise ValueError("max_output_bytes must be at least 1")
        self._docker = docker
        self._spec = spec
        self._ref = ref
        self._max_output_bytes = max_output_bytes
        self._user = f"{ENVIRONMENT_CONTAINER_UID}:{ENVIRONMENT_CONTAINER_GID}"
        self._container: aiodocker.containers.DockerContainer | None = None
        self._lock = asyncio.Lock()
        self._filesystem = _ShellFilesystem(self)
        self._background: set[asyncio.Task] = set()
        # A service sandbox: the reaper must leave the call
        # uids' processes alone (known from the spec, or the label on attach).
        self._service = spec is not None and spec.service_max_concurrent_calls is not None
        # A workspace sandbox with daemons: the reaper leaves their uids alone.
        self._daemons = spec is not None and bool(spec.daemon_defs)

    # -- identity and lifecycle --

    @property
    def ref(self) -> WorkspaceRef | None:
        return self._ref

    async def working_dir(self) -> str:
        await self._ensure_container()
        return ENVIRONMENT_WORK_DIR

    async def destroy(self) -> None:
        """Remove the container (force). Not part of the protocol: the holder
        of the ref calls it. A container that is already gone is fine."""
        if self._ref is None:
            return
        try:
            await self._docker.containers.container(self._ref.id).delete(force=True, v=True)
        except DockerError as exc:
            if exc.status != 404:
                raise
        self._container = None

    async def _ensure_container(self) -> aiodocker.containers.DockerContainer:
        if self._container is not None:
            return self._container
        # One environment even when first operations race (the protocol
        # makes the backend, not `Workspace`, own this lock).
        async with self._lock:
            if self._container is None:
                if self._ref is not None:
                    # Attach by ref — also our own container when an earlier
                    # first operation was cancelled after the create returned
                    # (never a second environment).
                    self._container = await self._attach(
                        self._ref.id, start_if_created=self._spec is not None
                    )
                else:
                    assert self._spec is not None
                    self._container = await self._create(self._spec)
        return self._container

    async def _attach(
        self, container_id: str, *, start_if_created: bool
    ) -> aiodocker.containers.DockerContainer:
        try:
            container = await self._docker.containers.get(container_id)
        except DockerError as exc:
            if exc.status == 404:
                raise WorkspaceUnavailableError(f"sandbox {container_id} is gone") from exc
            raise
        labels = container["Config"].get("Labels") or {}
        if labels.get(ENVIRONMENT_LABEL_MANAGED) != "true":
            raise WorkspaceUnavailableError(f"{container_id} is not a CollHive sandbox")
        self._service = ENVIRONMENT_LABEL_SERVICE_MAX_CALLS in labels
        self._daemons = ENVIRONMENT_LABEL_DAEMONS in labels
        state = container["State"]
        if start_if_created and state.get("Status") == "created":
            try:
                await container.start()
            except DockerError as exc:
                raise WorkspaceError(f"could not start the sandbox: {exc.message}") from exc
            return container
        if not state.get("Running"):
            raise WorkspaceUnavailableError(f"sandbox {container_id} is not running")
        return container

    async def _create(self, spec: ContainerSpec) -> aiodocker.containers.DockerContainer:
        body = build_container_create_body(spec)
        create = asyncio.ensure_future(self._docker.containers.create(config=body))

        def record_ref(task: asyncio.Future) -> None:
            # Recorded the moment the create returns — even if the caller
            # was cancelled meanwhile — so the holder can always clean up.
            if not task.cancelled() and task.exception() is None and self._ref is None:
                self._ref = WorkspaceRef(provider=PROVIDER, id=task.result().id)

        create.add_done_callback(record_ref)
        try:
            container = await asyncio.shield(create)
        except DockerError as exc:
            if exc.status == 404:
                raise SandboxImageMissingError(
                    f"image {spec.image!r} is not on the Docker host; build the environment first"
                ) from exc
            raise WorkspaceError(f"could not create the sandbox: {exc.message}") from exc
        try:
            await container.start()
        except DockerError as exc:
            raise WorkspaceError(f"could not start the sandbox: {exc.message}") from exc
        logger.info(
            "sandbox %s started (environment %s, session %s, runtime %s)",
            container.id[:12],
            spec.environment_id,
            spec.session_id,
            spec.runtime,
        )
        return container

    # -- commands --

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        stdin: bytes | None = None,
    ) -> CommandResult:
        argv = _argv(command, shell)
        validate_timeout(timeout)
        return await self._run(
            argv,
            env=env,
            timeout=timeout,
            max_output=self._max_output_bytes,
            stdin_data=stdin,
            read_output=True,
        )

    async def run_streaming(
        self,
        argv: list[str],
        *,
        timeout: float,
        env: Mapping[str, str],
        stdin: bytes | None = None,
    ) -> CommandResult:
        """`run` for a command that may stream: *env* carries the call's channel
        (`COLLHIVE_STREAM` and its limits, made by `open_stream_relay`), and the command finds
        `collhive-stream` on its PATH."""
        validate_timeout(timeout)
        return await self._run(
            argv,
            env=env,
            timeout=timeout,
            max_output=self._max_output_bytes,
            stdin_data=stdin,
            read_output=True,
            wrapper=_STREAM_ARGV_WRAPPER,
        )

    async def open_stream_relay(
        self,
        *,
        user: str | None,
        directory: str,
        on_data: Callable[[bytes], float | None],
        on_eof: Callable[[], None],
    ) -> DockerStreamRelay:
        """Start the relay of a streaming call (`RELAY_SCRIPT`) in *directory* as *user* (a
        service call's `uid:uid`; None: the sandbox user, whose commands share one identity, so
        the relay carries a `COLLHIVE_EXEC_ID` the reaper spares while it is registered).
        A sandbox that is gone raises `WorkspaceUnavailableError`."""
        container = await self._ensure_container()
        marker: str | None = None
        environment: dict[str, str] = {}
        if user is None:
            user = self._user
            marker = uuid.uuid4().hex
            environment[_EXEC_MARKER_ENV] = marker
            async with _reap_lock(container.id):
                _IN_FLIGHT.setdefault(container.id, set()).add(marker)
        try:
            execution = await container.exec(
                cmd=["/bin/sh", "-c", RELAY_SCRIPT, "sh", directory],
                stdout=True,
                stderr=True,
                stdin=False,
                tty=False,
                user=user,
                environment=environment,
                workdir=ENVIRONMENT_WORK_DIR,
            )
        except DockerError as exc:
            if marker is not None:
                _IN_FLIGHT.get(container.id, set()).discard(marker)
            if _unavailable(exc):
                raise _gone(exc) from exc
            raise
        return DockerStreamRelay(
            self,
            execution,
            user=user,
            directory=directory,
            marker=marker,
            container_id=container.id,
            on_data=on_data,
            on_eof=on_eof,
        )

    async def exec_quiet_as(self, cmd: list[str], *, user: str) -> int | None:
        """A short command of the channel (ring the bell, stop the relay), output discarded."""
        try:
            return await self._exec_quiet(cmd, user=user)
        except DockerError as exc:
            if _unavailable(exc):
                raise _gone(exc) from exc
            raise

    async def _run(
        self,
        argv: list[str],
        *,
        env: Mapping[str, str] | None,
        timeout: float | None,
        max_output: int,
        stdin_data: bytes | None,
        read_output: bool = False,
        wrapper: tuple[str, ...] = _ARGV_WRAPPER,
    ) -> CommandResult:
        """`run`, plus what the file operations need: their own output cap
        (a bounded read moves 1 MiB chunks) and data fed to stdin (a write
        streams the file instead of pasting it into argv). With *read_output* the command's
        output is read while its stdin is fed (a declared tool that takes a secret on stdin)."""
        container = await self._ensure_container()
        exec_id = uuid.uuid4().hex
        # The marker goes last, so a caller's env can never override it.
        environment = {**(env or {}), _EXEC_MARKER_ENV: exec_id}
        async with _reap_lock(container.id):
            # Registered while no reaper runs: the next one spares us.
            in_flight = _IN_FLIGHT.setdefault(container.id, set())
            in_flight.add(exec_id)
        try:
            try:
                execution = await container.exec(
                    cmd=[*wrapper, *argv],
                    stdout=True,
                    stderr=True,
                    stdin=stdin_data is not None,
                    tty=False,
                    user=self._user,
                    environment=environment,
                    workdir=ENVIRONMENT_WORK_DIR,
                )
            except DockerError as exc:
                if _unavailable(exc):
                    raise _gone(exc) from exc
                raise

            output = _Output(max_output)
            deadline = asyncio.timeout(timeout)
            try:
                async with deadline:
                    if stdin_data is None:
                        exit_code = await self._pump(execution, output)
                    elif read_output:
                        exit_code = await self._pump(execution, output, stdin_data)
                    else:
                        exit_code = await self._feed(execution, stdin_data)
            except _OutputLimitReached:
                await self._force_stopped(container, exec_id, output)
                stdout, stderr = output.text()
                raise WorkspaceOutputLimitError(
                    f"the command produced more than {max_output} bytes of output and was stopped",
                    limit=max_output,
                    stdout=stdout,
                    stderr=stderr,
                ) from None
            except TimeoutError:
                if not deadline.expired():
                    raise
                await self._force_stopped(container, exec_id, output)
                stdout, stderr = output.text()
                raise WorkspaceTimeoutError(
                    f"the command ran longer than {timeout}s and was stopped",
                    stdout=stdout,
                    stderr=stderr,
                ) from None
            except asyncio.CancelledError:
                # Stop the foreground work even though we are being cancelled:
                # the reaper runs as its own task, so it finishes regardless.
                in_flight.discard(exec_id)
                self._reap_in_background(container)
                raise
        finally:
            in_flight.discard(exec_id)
            if not in_flight:
                _IN_FLIGHT.pop(container.id, None)

        if exit_code is None or exit_code >= 128:
            # Killed by a signal: a normal result in a live container, but
            # the environment itself may be what died.
            await self._raise_if_container_gone(container, exit_code)
        if exit_code is None:
            raise WorkspaceError("the command ended without reporting an exit code")
        stdout, stderr = output.text()
        return CommandResult(exit_code=exit_code, stdout=stdout, stderr=stderr)

    async def _pump(
        self, execution: Any, output: _Output, stdin_data: bytes | None = None
    ) -> int | None:
        """Read the command's output until it exits (plus a short drain), and
        return its exit code. Raises `_OutputLimitReached` at the cap. With
        *stdin_data* (a service call's payload) it is written meanwhile and
        stdin is half-closed after it, the output staying readable."""
        try:
            stream_cm = execution.start(detach=False)
            async with stream_cm as stream:
                reader = asyncio.ensure_future(self._read(stream, output))
                exited = asyncio.ensure_future(self._wait_for_exit(execution))
                if stdin_data is not None:
                    self._require_half_close(stream)
                feeder = (
                    asyncio.ensure_future(self._send_stdin(stream, stdin_data))
                    if stdin_data is not None
                    else None
                )
                try:
                    await asyncio.wait({reader, exited}, return_when=asyncio.FIRST_COMPLETED)
                    if reader.done():
                        reader.result()  # EOF, or the cap
                        # At EOF the command has (almost always) exited: poll
                        # afresh from the shortest interval, not the poller's.
                        exited.cancel()
                        return await self._wait_for_exit(execution)
                    # The command exited but a background child may still
                    # hold the pipe: read what is there, briefly, then stop.
                    exit_code = exited.result()
                    await asyncio.wait({reader}, timeout=ENVIRONMENT_EXEC_DRAIN_GRACE_SECONDS)
                    if reader.done():
                        reader.result()
                    return exit_code
                finally:
                    tasks = [t for t in (reader, exited, feeder) if t is not None]
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except DockerError as exc:
            if _unavailable(exc):
                raise WorkspaceUnavailableError(f"the sandbox is gone: {exc.message}") from exc
            raise

    @staticmethod
    def _transport(stream: Any) -> Any:
        connection = stream._resp.connection  # private in aiodocker; pinned by a unit test
        return connection.transport if connection is not None else None

    @classmethod
    def _require_half_close(cls, stream: Any) -> None:
        """A call's payload is delivered by half-closing stdin; a connection
        that cannot (a TLS `DOCKER_HOST`) would make every call time out
        silently, so refuse it loudly."""
        transport = cls._transport(stream)
        if transport is None or not transport.can_write_eof():
            raise StdinHalfCloseUnsupportedError(
                "the Docker connection cannot half-close an exec's stdin (is DOCKER_HOST a TLS "
                "endpoint?), so a service call's payload cannot be delivered; use a local "
                "socket or an SSH/TCP endpoint without TLS"
            )

    @staticmethod
    async def _send_stdin(stream: Any, data: bytes) -> None:
        """Write *data* to the exec's stdin, then half-close the socket so the
        command sees EOF while its output stays readable (`Stream.close`
        would also end the reading). A command that exits without reading
        breaks the pipe: that is its business, the exit code tells."""
        try:
            for start in range(0, len(data), _FEED_CHUNK_BYTES):
                await stream.write_in(data[start : start + _FEED_CHUNK_BYTES])
            DockerWorkspaceBackend._transport(stream).write_eof()
        except (aiohttp.ClientError, ConnectionError, OSError, RuntimeError):
            return

    async def _feed(self, execution: Any, data: bytes) -> int | None:
        """Stream *data* to the command's stdin, then close it (EOF after the
        buffered data) and wait for the exit code. The command's output is
        not read: a file write produces none, and verifies its own size.

        The feed races the command's exit: a command that stops reading
        early (the write script refusing a directory, a FIFO, a read-only
        path) ends the feed at once, instead of blocking on a full pipe
        until the timeout (and the reaper)."""
        try:
            stream = execution.start(detach=False)
            async with stream:
                exited = asyncio.ensure_future(self._wait_for_exit(execution))

                async def write_all() -> None:
                    for start in range(0, len(data), _FEED_CHUNK_BYTES):
                        await stream.write_in(data[start : start + _FEED_CHUNK_BYTES])

                writer = asyncio.ensure_future(write_all())
                try:
                    await asyncio.wait({writer, exited}, return_when=asyncio.FIRST_COMPLETED)
                    if exited.done():
                        return exited.result()  # stopped reading early
                    writer.result()
                finally:
                    for task in (writer, exited):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(writer, exited, return_exceptions=True)
            # All data sent and stdin closed: poll afresh from the shortest
            # interval (the racing poller had backed off).
            return await self._wait_for_exit(execution)
        except DockerError as exc:
            if _unavailable(exc):
                raise _gone(exc) from exc
            raise

    @staticmethod
    async def _read(stream: Any, output: _Output) -> None:
        while True:
            try:
                message = await stream.read_out()
            except (aiohttp.ClientError, ConnectionError):
                return  # the connection dropped: the exit check decides why
            if message is None:
                return
            output.add(message.stream, message.data)

    @staticmethod
    async def _wait_for_exit(execution: Any) -> int | None:
        """Poll the exec until it stops running: from a few milliseconds
        (most commands are short), backing off to the steady interval."""
        interval = ENVIRONMENT_EXEC_FIRST_POLL_SECONDS
        loop = asyncio.get_running_loop()
        settle_by: float | None = None
        while True:
            info = await execution.inspect()
            if not info.get("Running"):
                if info.get("ExitCode") is not None:
                    return info["ExitCode"]
                # Stopped, but the daemon has not recorded the exit code yet
                # (the output stream can end first): give it a moment.
                if settle_by is None:
                    settle_by = loop.time() + ENVIRONMENT_EXEC_GONE_RECHECK_SECONDS
                elif loop.time() >= settle_by:
                    return None
                await asyncio.sleep(ENVIRONMENT_EXEC_FIRST_POLL_SECONDS)
                continue
            await asyncio.sleep(interval)
            interval = min(interval * 2, ENVIRONMENT_EXEC_POLL_INTERVAL_SECONDS)

    async def _raise_if_container_gone(self, container: Any, exit_code: int | None) -> None:
        """A signal exit is a normal result in a live sandbox; raise
        `WorkspaceUnavailableError` when the sandbox itself is what died.

        A `docker rm -f` marks the container `RemovalInProgress` and kills
        it, but the daemon can still report it running for a moment after
        the command's SIGKILL — so a 137 in an apparently live sandbox is
        re-checked briefly before it counts as a normal result."""
        deadline = asyncio.get_running_loop().time() + ENVIRONMENT_EXEC_GONE_RECHECK_SECONDS
        while True:
            try:
                info = await container.show()
            except DockerError as exc:
                if exc.status == 404:
                    raise WorkspaceUnavailableError("the sandbox was removed") from exc
                raise
            state = info["State"]
            if state.get("RemovalInProgress") or state.get("Dead"):
                raise WorkspaceUnavailableError("the sandbox is being removed")
            if not state.get("Running"):
                raise WorkspaceUnavailableError("the sandbox stopped")
            if exit_code != 137 or asyncio.get_running_loop().time() >= deadline:
                return
            await asyncio.sleep(ENVIRONMENT_EXEC_FIRST_POLL_SECONDS * 20)

    async def _force_stopped(self, container: Any, exec_id: str, output: _Output) -> None:
        """After a timeout or the output cap: reap, and destroy the sandbox
        (`SandboxDestroyedError`, with the output so far) if the reaper
        fails or anything survives it."""
        _IN_FLIGHT.get(container.id, set()).discard(exec_id)
        if await self._reap(container):
            return
        await self._destroy_container(container)
        stdout, stderr = output.text()
        raise SandboxDestroyedError(
            "the stopped command could not be cleaned up, so the sandbox was destroyed",
            stdout=stdout,
            stderr=stderr,
        )

    async def _reap(self, container: Any) -> bool:
        """Run the reaper (`_REAP_SCRIPT`), bounded. True only when it ran
        and nothing survived; never raises."""
        async with _reap_lock(container.id):
            return await self._reap_locked(container)

    async def _reap_locked(self, container: Any) -> bool:
        reap_id = uuid.uuid4().hex
        in_flight = _IN_FLIGHT.setdefault(container.id, set())
        spared = sorted(in_flight)
        in_flight.add(reap_id)
        try:
            async with asyncio.timeout(ENVIRONMENT_EXEC_KILL_TIMEOUT_SECONDS):
                reaper = await container.exec(
                    cmd=["/bin/sh", "-c", _REAP_SCRIPT, "sh", reap_id, *spared],
                    stdout=True,
                    stderr=True,
                    stdin=False,
                    tty=False,
                    user=self._user,
                    environment={
                        _EXEC_MARKER_ENV: reap_id,
                        **(
                            {_REAP_SKIP_UIDS_ENV: _SERVICE_UID_RANGE}
                            if self._service
                            else {_REAP_SKIP_UIDS_ENV: _DAEMON_UID_RANGE}
                            if self._daemons
                            else {}
                        ),
                    },
                    workdir=ENVIRONMENT_WORK_DIR,
                )
                async with reaper.start(detach=False) as stream:
                    while await stream.read_out() is not None:
                        pass
                exit_code = await self._wait_for_exit(reaper)
        except (DockerError, aiohttp.ClientError, ConnectionError, TimeoutError) as exc:
            logger.warning("the reaper could not run in sandbox %s: %r", container.id[:12], exc)
            return False
        except Exception:  # noqa: BLE001 - fail closed: an unknown failure destroys the sandbox
            logger.exception("the reaper failed unexpectedly in sandbox %s", container.id[:12])
            return False
        finally:
            in_flight.discard(reap_id)
        if exit_code != 0:
            logger.warning(
                "the reaper left survivors in sandbox %s (exit %s)", container.id[:12], exit_code
            )
            return False
        return True

    async def _destroy_container(self, container: Any) -> None:
        try:
            await container.delete(force=True, v=True)
        except DockerError as exc:
            if exc.status not in (404, 409):  # gone, or removal already in progress
                logger.error("could not destroy sandbox %s: %r", container.id[:12], exc)
                raise
        _IN_FLIGHT.pop(container.id, None)
        _REAPING.pop(container.id, None)
        self._container = None
        logger.warning("sandbox %s destroyed after a failed cleanup", container.id[:12])

    async def reap_after_stop(self) -> bool:
        """The cleanup of a command that was stopped on purpose: the reaper, and the sandbox
        destroyed when it fails or anything survives it. True: the sandbox is still there."""
        container = await self._ensure_container()
        if await self._reap(container):
            return True
        await self._destroy_container(container)
        return False

    async def _reap_or_destroy(self, container: Any) -> None:
        try:
            if not await self._reap(container):
                await self._destroy_container(container)
        except Exception:  # noqa: BLE001 - a background safety net must not crash silently
            logger.exception("cleanup after a cancelled command failed")

    def _reap_in_background(self, container: Any) -> None:
        task = asyncio.ensure_future(self._reap_or_destroy(container))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # -- service calls --

    async def run_call(
        self,
        argv: list[str],
        *,
        uid: int,
        payload: bytes,
        timeout: float,
        max_output: int,
        data_dir: bool = False,
        data_readonly: bool = False,
        stream_env: Mapping[str, str] | None = None,
    ) -> CallRun:
        """Run *argv* as numeric uid:gid *uid* (a pool uid with no passwd
        entry), *payload* on stdin, in `/work`, output capped while it
        streams. The environment carries nothing but HOME, TMPDIR and PATH
        defaults. A timeout or the cap ends the wait only: the caller's
        cleanup (`cleanup_uid`) is what stops the processes. A sandbox that
        is gone raises `WorkspaceUnavailableError`. *data_dir*: the sandbox has a persistent
        data folder, so the call's environment names it (`COLLHIVE_DATA_DIR`); *data_readonly*:
        it is mounted read-only (full), so the environment says so (`COLLHIVE_DATA_READONLY=1`)."""
        container = await self._ensure_container()
        execution = await self._call_exec(
            container,
            argv,
            uid,
            data_dir=data_dir,
            data_readonly=data_readonly,
            extra_env=stream_env,
        )
        output = _Output(max_output)
        deadline = asyncio.timeout(timeout)
        outcome = "completed"
        exit_code: int | None = None
        try:
            async with deadline:
                exit_code = await self._pump(execution, output, payload)
        except _OutputLimitReached:
            outcome = "output_limit"
        except TimeoutError:
            if not deadline.expired():
                raise
            outcome = "timeout"
        if outcome == "completed" and (exit_code is None or exit_code >= 128):
            await self._raise_if_container_gone(container, exit_code)
        stdout, stderr = output.text()
        return CallRun(outcome=outcome, exit_code=exit_code, stdout=stdout, stderr=stderr)

    async def _call_exec(
        self,
        container: Any,
        argv: list[str],
        uid: int,
        *,
        data_dir: bool = False,
        data_readonly: bool = False,
        extra_env: Mapping[str, str] | None = None,
    ) -> Any:
        """The exec of a call (or a session's process): numeric uid:gid *uid*, stdin open, the
        call's private temp directory (made by the argv's wrapper, removed by the uid
        cleanup) as HOME and TMPDIR, so nothing of one call is on another's path. With
        *data_dir* (the sandbox has a persistent data folder) the environment also names it,
        `COLLHIVE_DATA_DIR`; the exec holds the folder's group through the container's
        `GroupAdd`, which Docker applies to an exec that names a user."""
        environment = {"HOME": service_call_tmpdir(uid), "TMPDIR": service_call_tmpdir(uid)}
        if data_dir:
            environment[SERVICE_DATA_ENV] = SERVICE_DATA_DIR
            if data_readonly:
                environment[SERVICE_DATA_READONLY_ENV] = "1"
        if extra_env:
            # The channel's variables (a call that may stream); never a name the call itself
            # was given above.
            environment.update(extra_env)
        try:
            return await container.exec(
                cmd=argv,
                stdout=True,
                stderr=True,
                stdin=True,
                tty=False,
                user=f"{uid}:{uid}",
                environment=environment,
                workdir=ENVIRONMENT_WORK_DIR,
            )
        except DockerError as exc:
            if _unavailable(exc):
                raise _gone(exc) from exc
            raise

    async def open_process(
        self,
        argv: list[str],
        *,
        uid: int,
        max_line_bytes: int,
        data_dir: bool = False,
        data_readonly: bool = False,
        stream_env: Mapping[str, str] | None = None,
    ) -> ProcessChannel:
        """Start *argv* as pool uid *uid* like a call, but keep it open: the returned channel
        sends it one line at a time and reads one line back. Stopping it
        is the caller's: `ProcessChannel.close` only lets go of the stream, the uid cleanup
        (`cleanup_uid`) kills the processes. A sandbox that is gone raises
        `WorkspaceUnavailableError`. *data_dir* as in `run_call`."""
        container = await self._ensure_container()
        execution = await self._call_exec(
            container,
            argv,
            uid,
            data_dir=data_dir,
            data_readonly=data_readonly,
            extra_env=stream_env,
        )
        channel = ProcessChannel(execution, max_line_bytes=max_line_bytes)
        try:
            await channel.open()
        except DockerError as exc:
            if _unavailable(exc):
                raise _gone(exc) from exc
            raise
        return channel

    async def run_daemon(
        self,
        argv: list[str],
        *,
        uid: int,
        environment: Mapping[str, str],
        on_output: Callable[[bytes], None],
        on_started: Callable[[], None],
        stdin: bytes | None = None,
    ) -> int | None:
        """Run a service daemon as numeric uid:gid *uid* (outside the call pool) and wait for it
        to exit: the exec's stdout and stderr go to *on_output* as they arrive, *on_started* is
        called once the exec is running. Returns its exit code (None: not reported). The
        exec holds no stdin, except *stdin* (a workspace's secret settings): written once, then
        EOF. Cancelling this only lets go of the stream: stopping the process
        is `stop_daemon_uid`. A sandbox that is gone raises `WorkspaceUnavailableError`."""
        if not SERVICE_DAEMON_UID_MIN <= uid <= SERVICE_DAEMON_UID_MAX:
            raise ValueError(f"uid {uid} is not a daemon uid")
        container = await self._ensure_container()
        try:
            execution = await container.exec(
                cmd=argv,
                stdout=True,
                stderr=True,
                stdin=stdin is not None,
                tty=False,
                user=f"{uid}:{uid}",
                environment=dict(environment),
                workdir=ENVIRONMENT_WORK_DIR,
            )
            async with execution.start(detach=False) as stream:
                if stdin is not None:
                    asyncio.ensure_future(self._send_stdin(stream, stdin))
                on_started()
                while True:
                    try:
                        message = await stream.read_out()
                    except (aiohttp.ClientError, ConnectionError, OSError, RuntimeError):
                        break  # the connection dropped: the exit check decides why
                    if message is None:
                        break
                    on_output(message.data)
            return await self._wait_for_exit(execution)
        except DockerError as exc:
            if _unavailable(exc):
                raise _gone(exc) from exc
            raise

    async def check_as(
        self,
        argv: list[str],
        *,
        uid: int,
        environment: Mapping[str, str],
        timeout: float,
    ) -> int | None:
        """Run a short command as daemon uid *uid* (a ready check), output discarded, bounded by
        *timeout*; its exit code. Raises on a failure to run it."""
        if not SERVICE_DAEMON_UID_MIN <= uid <= SERVICE_DAEMON_UID_MAX:
            raise ValueError(f"uid {uid} is not a daemon uid")
        try:
            return await self._exec_quiet(
                argv, user=f"{uid}:{uid}", environment=environment, timeout=timeout
            )
        except DockerError as exc:
            if _unavailable(exc):
                raise _gone(exc) from exc
            raise

    async def kill_daemon_uid(self, uid: int) -> None:
        """SIGKILL everything daemon uid *uid* runs (what a daemon's previous run left behind,
        before it is started again). Safe: the uid is the daemon's own, shared with no call."""
        if not SERVICE_DAEMON_UID_MIN <= uid <= SERVICE_DAEMON_UID_MAX:
            raise ValueError(f"uid {uid} is not a daemon uid")
        try:
            await self._exec_quiet(["/bin/sh", "-c", "kill -9 -1"], user=f"{uid}:{uid}")
        except DockerError as exc:
            if _unavailable(exc):
                raise _gone(exc) from exc
            raise

    async def stop_daemon_uid(self, uid: int, grace: float) -> None:
        """Stop what daemon uid *uid* runs: SIGTERM to all of it, up to *grace* seconds for it
        to go (counted from `/proc` as the sandbox user), then SIGKILL. Best effort and
        bounded; the container's removal follows."""
        if not SERVICE_DAEMON_UID_MIN <= uid <= SERVICE_DAEMON_UID_MAX:
            raise ValueError(f"uid {uid} is not a daemon uid")
        sandbox_user = f"{ENVIRONMENT_CONTAINER_UID}:{ENVIRONMENT_CONTAINER_GID}"
        await self._exec_quiet(["/bin/sh", "-c", "kill -TERM -1"], user=f"{uid}:{uid}")
        loop = asyncio.get_running_loop()
        end = loop.time() + grace
        while loop.time() < end:
            counted = await self._exec_quiet(
                ["/bin/sh", "-c", _COUNT_UID_SCRIPT, "sh", str(uid)], user=sandbox_user
            )
            if counted == 0:
                return
            await asyncio.sleep(SERVICE_CALL_CLEANUP_ROUND_PAUSE_SECONDS)
        await self._exec_quiet(["/bin/sh", "-c", "kill -9 -1"], user=f"{uid}:{uid}")

    async def _exec_quiet(
        self,
        cmd: list[str],
        *,
        user: str,
        environment: Mapping[str, str] | None = None,
        timeout: float = SERVICE_CALL_CLEANUP_EXEC_TIMEOUT_SECONDS,
    ) -> int | None:
        """Run a short cleanup command, output discarded, bounded. Returns its
        exit code; raises on any failure to run it."""
        container = await self._ensure_container()
        async with asyncio.timeout(timeout):
            execution = await container.exec(
                cmd=cmd,
                stdout=True,
                stderr=True,
                stdin=False,
                tty=False,
                user=user,
                **({"environment": dict(environment)} if environment is not None else {}),
                workdir=ENVIRONMENT_WORK_DIR,
            )
            try:
                await self._pump(execution, _Output(64 * 1024))
            except _OutputLimitReached:
                pass
            return await self._wait_for_exit(execution)

    async def cleanup_uid(self, uid: int) -> bool:
        """Leave nothing of call uid *uid* in the sandbox: `kill -9 -1` as the
        uid in rounds until a count of its processes (read as the sandbox
        user from `/proc`) says none is left, then remove what it owns that
        outlives a process (files in `/tmp`, `/dev/shm`, `/dev/mqueue`; SysV
        shm / msg / sem objects) and check none remains. True only when all
        of it held, within `SERVICE_CALL_CLEANUP_TOTAL_SECONDS`; never raises
        (a cleanup that cannot run is a failed one). Never a daemon's uid: a daemon is long-lived
        by design, and nothing here may stop one."""
        if SERVICE_DAEMON_UID_MIN <= uid <= SERVICE_DAEMON_UID_MAX:
            raise ValueError(f"uid {uid} is a daemon's, never a call's")
        try:
            async with asyncio.timeout(SERVICE_CALL_CLEANUP_TOTAL_SECONDS):
                return await self._cleanup_uid(uid)
        except Exception as exc:  # noqa: BLE001 - fail closed: the uid is quarantined
            logger.warning("cleanup of call uid %s failed: %r", uid, exc)
            return False

    async def _cleanup_uid(self, uid: int) -> bool:
        sandbox_user = f"{ENVIRONMENT_CONTAINER_UID}:{ENVIRONMENT_CONTAINER_GID}"
        for _ in range(SERVICE_CALL_CLEANUP_ROUNDS):
            # `kill -9 -1` spares its caller, so this exits 0.
            await self._exec_quiet(["/bin/sh", "-c", "kill -9 -1"], user=f"{uid}:{uid}")
            counted = await self._exec_quiet(
                ["/bin/sh", "-c", _COUNT_UID_SCRIPT, "sh", str(uid)], user=sandbox_user
            )
            if counted == 0:
                break
            await asyncio.sleep(SERVICE_CALL_CLEANUP_ROUND_PAUSE_SECONDS)
        else:
            logger.warning("call uid %s still has processes after cleanup rounds", uid)
            return False
        removed = await self._exec_quiet(
            ["/bin/sh", "-c", _REMOVE_UID_FILES_SCRIPT, "sh", str(uid)], user=f"{uid}:{uid}"
        )
        return removed == 0

    async def pool_uids_in_use(self) -> list[int]:
        """Every call-pool uid that owns a process, file or SysV object in
        this sandbox (what a previous runner's calls left): read as the
        sandbox user. Raises on a failure to look."""
        container = await self._ensure_container()
        output = _Output(64 * 1024)
        async with asyncio.timeout(SERVICE_CALL_CLEANUP_EXEC_TIMEOUT_SECONDS):
            execution = await container.exec(
                cmd=[
                    "/bin/sh",
                    "-c",
                    _FIND_POOL_UIDS_SCRIPT,
                    "sh",
                    str(SERVICE_CALL_UID_MIN),
                    str(SERVICE_CALL_UID_MAX),
                ],
                stdout=True,
                stderr=True,
                stdin=False,
                tty=False,
                user=f"{ENVIRONMENT_CONTAINER_UID}:{ENVIRONMENT_CONTAINER_GID}",
                workdir=ENVIRONMENT_WORK_DIR,
            )
            with contextlib.suppress(_OutputLimitReached):
                await self._pump(execution, output)
            await self._wait_for_exit(execution)
        return sorted({int(w) for w in output.text()[0].split() if w.isdigit()})

    # -- files: reads bounded here; the rest is pydantic-ai's shell-derived
    # filesystem over `run` (writes are bounded by the caller's data) --

    async def read_bytes(self, path: str) -> bytes:
        return await self.read_bytes_bounded(path, ENVIRONMENT_FILE_MAX_BYTES)

    async def read_bytes_bounded(self, path: str, limit: int) -> bytes:
        """Read a regular file, bounded WHILE reading: chunk by chunk, raising
        `WorkspaceFileTooLargeError` as soon as more than *limit* bytes have
        come back — never trusting a size read beforehand (a file swapped
        between a stat and the read cannot get past the cap). Replaces
        pydantic-ai's shell read, which sizes the read from a stat."""
        data = bytearray()
        index = 0
        while True:
            result = await self._run(
                ["/bin/sh", "-c", _READ_CHUNK_SCRIPT, "sh", path, str(index)],
                env=None,
                timeout=ENVIRONMENT_FILE_OP_TIMEOUT_SECONDS,
                max_output=_READ_CHUNK_OUTPUT_BYTES,
                stdin_data=None,
            )
            error = _FILE_ERRORS.get(result.exit_code)
            if error is not None:
                raise error(path)
            if result.exit_code != 0:
                raise WorkspaceError(result.stderr.strip() or f"could not read {path!r}")
            try:
                chunk = base64.b64decode(result.stdout, validate=False)
            except ValueError as exc:
                raise WorkspaceError(f"damaged output reading {path!r}") from exc
            data += chunk
            if len(data) > limit:
                raise WorkspaceFileTooLargeError(f"{path!r} is larger than {limit} bytes")
            if len(chunk) < _READ_CHUNK_BYTES:
                return bytes(data)
            index += 1

    async def list_regular_files(
        self, path: str, limit: int
    ) -> tuple[list[tuple[str, int, int]], bool]:
        """The regular files directly in directory *path*: `(name, size,
        mtime)` each, at most *limit*, and whether there were more. Symlinks,
        subdirectories and special files are skipped (`_LIST_SCRIPT`)."""
        result = await self._run(
            ["/bin/sh", "-c", _LIST_SCRIPT, "sh", path, str(limit)],
            env=None,
            timeout=ENVIRONMENT_FILE_OP_TIMEOUT_SECONDS,
            max_output=self._max_output_bytes,
            stdin_data=None,
        )
        error = _FILE_ERRORS.get(result.exit_code)
        if error is not None:
            raise error(path)
        if result.exit_code != 0:
            raise WorkspaceError(result.stderr.strip() or f"could not list {path!r}")
        entries: list[tuple[str, int, int]] = []
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
                continue
            try:
                name = base64.b64decode(parts[0], validate=True).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                continue  # a name that is not UTF-8 cannot be handled further on
            entries.append((name, int(parts[1]), int(parts[2])))
        return entries[:limit], len(entries) > limit

    async def disk_usage(self, path: str) -> tuple[int, int] | None:
        """`(used_bytes, total_bytes)` of the filesystem holding *path*, as
        `df` inside the sandbox reports it; None when it cannot be read."""
        result = await self._run(
            ["/bin/sh", "-c", _DISK_SCRIPT, "sh", path],
            env=None,
            timeout=SANDBOX_INSPECT_TIMEOUT_SECONDS,
            max_output=64 * 1024,
            stdin_data=None,
        )
        if result.exit_code != 0:
            return None
        return parse_disk_usage(result.stdout)

    async def list_processes(self, limit: int) -> tuple[list[SandboxProcess], bool]:
        """The processes in the sandbox (program name and numbers only — see
        `_PROCESS_SCRIPT`), oldest first, at most *limit*."""
        result = await self._run(
            ["/bin/sh", "-c", _PROCESS_SCRIPT],
            env=None,
            timeout=SANDBOX_INSPECT_TIMEOUT_SECONDS,
            max_output=self._max_output_bytes,
            stdin_data=None,
        )
        if result.exit_code != 0:
            raise WorkspaceError("could not list the processes")
        return parse_process_list(result.stdout, limit)

    async def write_bytes(self, path: str, data: bytes, *, mode: str | None = None) -> None:
        """Write a file by streaming it to `cat` on stdin — one command,
        instead of pydantic-ai's shell write, which pastes 64 K of base64 into
        argv per command (16 MiB took ~50 s on a real daemon). Same contract:
        through symlinks, parents created, an existing file's mode kept, the
        target replaced only once the whole content arrived (the script
        checks the size it received before the final `mv`)."""
        destination = await self._filesystem.realpath(path)
        result = await self._run(
            [
                "/bin/sh",
                "-c",
                _WRITE_SCRIPT,
                "sh",
                destination,
                str(len(data)),
                uuid.uuid4().hex,
                mode or "",
            ],
            env=None,
            timeout=ENVIRONMENT_FILE_OP_TIMEOUT_SECONDS,
            max_output=self._max_output_bytes,
            stdin_data=data,
        )
        error = _FILE_ERRORS.get(result.exit_code)
        if error is not None:
            raise error(path)
        if result.exit_code == _EXIT_SHORT_WRITE:
            raise WorkspaceError(f"the write of {path!r} was cut short; nothing was replaced")
        if result.exit_code != 0:
            raise WorkspaceError(f"could not write {path!r} (exit {result.exit_code})")

    async def stat(self, path: str) -> FileEntry:
        return await self._filesystem.stat(path)

    async def list_dir(self, path: str) -> Sequence[FileEntry]:
        return await self._filesystem.list_dir(path)

    async def make_dir(self, path: str) -> None:
        await self._filesystem.make_dir(path)

    async def remove(self, path: str) -> None:
        await self._filesystem.remove(path)

    async def exists(self, path: str) -> bool:
        return await self._filesystem.exists(path)
