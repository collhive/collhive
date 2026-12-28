"""The runner's bookkeeping for service calls.

A service's calls run in ONE hardened sandbox, each as its own numeric uid
from a fixed pool (`SERVICE_CALL_UID_MIN`..`MAX`). Isolation between
concurrent calls is the kernel's: different uids cannot read each other's
`/proc/<pid>/environ`, `fd`, `mem`, or files. What this module
holds is the state around that, in this runner process's memory:

- `CallUidPool`: which uids are free, in use or quarantined. ONE pool for the
  whole runner, not one per sandbox - `RLIMIT_NPROC` counts a uid host-wide
  (there is no user-namespace remap), so two sandboxes sharing a uid would
  share its process limit. A uid whose cleanup failed is quarantined until
  its sandbox is gone; it is never handed out again meanwhile.
- `ServiceCallBook`: per sandbox, the calls in flight (the cap holds across
  every backend process because the count lives here), consecutive cleanup
  failures (the sandbox is destroyed at `SERVICE_CALL_CLEANUP_FAILURES_MAX`)
  and the uids already made clean since this runner started (a runner restart
  can leave a process of a pool uid in a sandbox that survived it, so a uid's
  first use in a sandbox is preceded by a cleanup).

The command a call runs is built here and nowhere else: the caller names a
runtime, never an argv.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from typing import Any

from backend.constants import (
    ENVIRONMENT_LABEL_SERVICE_PROXY_ENV,
    SERVICE_CALL_FSIZE_BYTES,
    SERVICE_CALL_NPROC,
    SERVICE_CALL_UID_MAX,
    SERVICE_CALL_UID_MIN,
    SERVICE_PROXYCHAINS_CONF_PATH,
    SERVICE_RUN_COMMANDS,
    WORKSPACE_DAEMON_TMP_PREFIX,
)

PRLIMIT = "/usr/bin/prlimit"
PROXYCHAINS = "/usr/bin/proxychains4"
SH = "/bin/sh"
# Makes the call's private temp directory (`$TMPDIR`, `/tmp/call-<uid>`: the exec's
# environment, see `DockerWorkspaceBackend.run_call`) and becomes the run command.
# No `-p`: a directory that already exists (planted by a concurrent call, which may
# create anything in the sticky /tmp) fails the mkdir, so the call never runs in a
# directory another uid owns. The removal is the uid cleanup after the call.
_MAKE_TMPDIR = 'mkdir -m 0700 -- "$TMPDIR" && exec "$@"'
# With a persistent data folder the call also runs with umask 007: what it writes in `/data`
# is group-writable (the folder is shared through its group, see `service_data`), and no file
# it makes anywhere is readable by another uid. Only then, so a service without a folder
# runs exactly as before.
_MAKE_TMPDIR_DATA = "umask 007 && " + _MAKE_TMPDIR
# Loopback is never proxied: a call reaches a daemon of its service on 127.0.0.1 directly. The
# CIDR is for the clients that honour one (requests, curl, Go); urllib ignores it.
PROXY_BYPASS = "localhost,127.0.0.1,::1,127.0.0.0/8"
# A sandbox of a context API 3 service with network access: the egress proxy as HTTPS_PROXY (never
# HTTP_PROXY: plain http stays on proxychains, which tunnels it unchanged, where an absolute-form
# request through the proxy would lose `Upgrade` and keep-alive), for the clients that resolve
# names themselves (libcurl with c-ares, Go) and so bypass the proxychains hook. The address is
# read from the sandbox's own proxychains config (an IP literal: the proxy's alias cannot be
# resolved here), and exported by the wrapper, after the exec's environment, so nothing a service
# or a daemon declares can replace them. The wrapper's own shell variables are `_collhive_`
# prefixed and unset again, so none collides with a name of the daemon's own `env`.
_PROXY_ENV = (
    "_collhive_u=; _collhive_l=; while read -r _collhive_k _collhive_h _collhive_p; do "
    '[ "$_collhive_k" = http ] && { _collhive_u="http://$_collhive_h:$_collhive_p"; break; }; '
    f"done < {SERVICE_PROXYCHAINS_CONF_PATH}; "
    '[ -n "$_collhive_u" ] || exit 1; '
    # Only when the config also exempts the proxy's own address (`localnet`): a client talking to
    # the proxy would otherwise be tunnelled through it a second time and refused.
    "while read -r _collhive_k _collhive_n; do "
    '[ "$_collhive_k" = localnet ] && [ "$_collhive_n" = "$_collhive_h/255.255.255.255" ] '
    "&& { _collhive_l=1; break; }; "
    f"done < {SERVICE_PROXYCHAINS_CONF_PATH}; "
    '[ -z "$_collhive_l" ] || export HTTPS_PROXY="$_collhive_u" https_proxy="$_collhive_u" '
    f'NO_PROXY="{PROXY_BYPASS}" no_proxy="{PROXY_BYPASS}"; '
    "unset _collhive_u _collhive_l _collhive_k _collhive_h _collhive_p _collhive_n; "
)


def proxy_env_of(summary: Mapping[str, Any]) -> bool:
    """Whether a sandbox's calls and daemons get the egress proxy variables: its create-time
    label (a container list summary or an inspect). A sandbox an older runner made has none, so
    it reads as false and behaves as it always did."""
    labels = summary.get("Labels") or (summary.get("Config") or {}).get("Labels") or {}
    return labels.get(ENVIRONMENT_LABEL_SERVICE_PROXY_ENV) == "1"


def build_call_argv(
    runtime: str,
    *,
    proxychains: bool,
    run_commands: Mapping[str, tuple[str, ...]] = SERVICE_RUN_COMMANDS,
    nproc: int = SERVICE_CALL_NPROC,
    data_bytes: int | None = None,
    fsize_bytes: int = SERVICE_CALL_FSIZE_BYTES,
    data_dir: bool = False,
    proxy_env: bool = False,
) -> list[str]:
    """`prlimit --nproc=N:N [--data=D:D] --fsize=F:F -- sh -c '<make $TMPDIR>;
    exec "$@"' sh [proxychains4 -q -f <conf>] <run command>`.
    The limits are in the exec wrapper, outside the call's reach: it can lower
    its own limits but not raise them without a capability. `--data` is
    RLIMIT_DATA (private writable memory), never `--as`: V8 reserves address
    space it does not commit, so an address-space limit kills Node.
    *data_bytes* is the call's share of the container's memory
    (`service_call_memory_bytes`); None leaves it unlimited (tests only). *data_dir*: the
    sandbox has a persistent data folder, so the call runs with umask 007. *proxy_env* (with
    *proxychains*): the wrapper also exports the egress proxy variables (`_PROXY_ENV`)."""
    if runtime not in run_commands:
        raise ValueError(f"unknown service runtime {runtime!r}")
    argv = [PRLIMIT, f"--nproc={nproc}:{nproc}"]
    if data_bytes is not None:
        argv.append(f"--data={data_bytes}:{data_bytes}")
    argv += [
        f"--fsize={fsize_bytes}:{fsize_bytes}",
        "--",
        SH,
        "-c",
        (_PROXY_ENV if proxychains and proxy_env else "")
        + (_MAKE_TMPDIR_DATA if data_dir else _MAKE_TMPDIR),
        "sh",
    ]
    if proxychains:
        argv += [PROXYCHAINS, "-q", "-f", SERVICE_PROXYCHAINS_CONF_PATH]
    return [*argv, *run_commands[runtime]]


# A daemon's wrapper: its private $TMPDIR is made fresh at every (re)start. A directory left by
# the previous run is the daemon's own and goes; one another uid planted cannot be removed (the
# sticky /tmp), so the `mkdir` fails and the daemon does not run in a directory it does not own.
_MAKE_DAEMON_TMPDIR = 'rm -rf -- "$TMPDIR" 2>/dev/null; mkdir -m 0700 -- "$TMPDIR" && exec "$@"'
_MAKE_DAEMON_TMPDIR_DATA = "umask 007 && " + _MAKE_DAEMON_TMPDIR
# Exit 0 when a socket of uid $2 LISTENs on port $1 at an address that loopback reaches (read as
# any uid from the container's own /proc/net, so it needs no tool the image may lack). The uid
# is field 8 of a line: a call that squats the daemon's port is not the daemon.
PORT_READY_SCRIPT = r"""
hex=$(printf '%04X' "$1")
for f in /proc/net/tcp /proc/net/tcp6; do
  {
    while read -r sl local remote st queues timer retrans sockuid rest; do
      [ "$st" = 0A ] || continue
      [ "$sockuid" = "$2" ] || continue
      case $local in
        00000000:$hex|0100007F:$hex|00000000000000000000000000000000:$hex) exit 0;;
        00000000000000000000000001000000:$hex|0000000000000000FFFF00000100007F:$hex) exit 0;;
      esac
    done < "$f"
  } 2>/dev/null
done
exit 1
"""


def build_daemon_argv(
    command: list[str],
    *,
    max_processes: int,
    memory_mib: int,
    proxychains: bool,
    data_dir: bool = False,
    proxy_env: bool = False,
) -> list[str]:
    """What a daemon runs: the same wrapper a call gets (prlimit with the daemon's own process
    limit and its own `--data` memory limit, its private `$TMPDIR`, proxychains4 when the
    sandbox has network access so its egress goes through the egress proxy and allowlist), then
    its command. The memory is added to the container's, not carved out of the calls' share, so
    the limit is the daemon's own `memory_mib` (RLIMIT_DATA, never address space: see
    `build_call_argv`)."""
    data_bytes = memory_mib * 1024 * 1024
    argv = [
        PRLIMIT,
        f"--nproc={max_processes}:{max_processes}",
        f"--data={data_bytes}:{data_bytes}",
        "--",
        SH,
        "-c",
        (_PROXY_ENV if proxychains and proxy_env else "")
        + (_MAKE_DAEMON_TMPDIR_DATA if data_dir else _MAKE_DAEMON_TMPDIR),
        "sh",
    ]
    if proxychains:
        argv += [PROXYCHAINS, "-q", "-f", SERVICE_PROXYCHAINS_CONF_PATH]
    return [*argv, *command]


# A WORKSPACE daemon's wrapper. An environment's image is any image, so it cannot rely on
# `prlimit` (a service's image is built with it): the limits are the shell's own (`ulimit`, set
# before the daemon execs, outside its reach to raise). The umask lets the commands write what the
# daemon wrote in `/work` (the group's), and its private `$TMPDIR` is a new directory at every
# start, under a name nobody can know beforehand (a random one read from the kernel with the
# shell's own `read`): the sticky `/tmp` lets the model, in the same sandbox, create a directory
# or link of a name it can predict, and a predictable name would then stop the daemon from
# starting. What earlier starts left (the daemon's own, so it can) goes first. The network is the
# sandbox's own: the egress proxy variables are in the container's environment, and a sandbox
# without internet has only loopback.
#
# The process limit is `ulimit -u` in every shell but dash's, whose `-p` is the same limit (and
# whose `-u` is an illegal option), so it tries the one and then the other.
_NPROC_LIMIT = "{{ ulimit -u {processes} 2>/dev/null || ulimit -p {processes}; }}"
_WORKSPACE_DAEMON_SCRIPT = (
    _NPROC_LIMIT + " && ulimit -d {data_kib} && umask 002 && "
    "{{ rm -rf -- " + WORKSPACE_DAEMON_TMP_PREFIX + "{uid}-* 2>/dev/null; "
    "read -r token < /proc/sys/kernel/random/uuid && "
    "TMPDIR=" + WORKSPACE_DAEMON_TMP_PREFIX + '{uid}-"$token" && HOME="$TMPDIR" && '
    'export TMPDIR HOME && mkdir -m 0700 -- "$TMPDIR" && exec "$@"; }}'
)


def build_workspace_daemon_argv(
    command: list[str], *, max_processes: int, memory_mib: int, uid: int
) -> list[str]:
    """What a workspace daemon runs: the shell wrapper above, then its command."""
    script = _WORKSPACE_DAEMON_SCRIPT.format(
        processes=int(max_processes), data_kib=int(memory_mib) * 1024, uid=int(uid)
    )
    return [SH, "-c", script, "sh", *command]


def build_workspace_ready_argv(
    command: list[str] | None, port: int | None, max_processes: int, *, uid: int
) -> list[str]:
    """A workspace daemon's ready check, as `build_ready_argv` with the shell's process limit."""
    if (command is None) == (port is None):
        raise ValueError("a ready check is exactly one of a command or a port")
    if port is not None:
        return [SH, "-c", PORT_READY_SCRIPT, "sh", str(port), str(uid)]
    assert command is not None
    script = _NPROC_LIMIT.format(processes=int(max_processes)) + ' && exec "$@"'
    return [SH, "-c", script, "sh", *command]


def build_ready_argv(
    command: list[str] | None, port: int | None, max_processes: int, *, uid: int
) -> list[str]:
    """The ready check, run as the daemon's uid: a `command` that must exit 0 (under the
    daemon's process limit), or the port script for a local `port` that a socket of *uid*
    listens on."""
    if (command is None) == (port is None):
        raise ValueError("a ready check is exactly one of a command or a port")
    if port is not None:
        return [SH, "-c", PORT_READY_SCRIPT, "sh", str(port), str(uid)]
    assert command is not None
    return [PRLIMIT, f"--nproc={max_processes}:{max_processes}", "--", *command]


def proxychains_conf(host: str, port: int) -> bytes:
    """The fixed proxychains-ng config of a service sandbox with network
    access: the egress proxy as an IP literal (proxychains cannot use the
    proxy's network alias), names resolved remotely by the proxy
    (`proxy_dns`, fake `224.x` addresses in the sandbox), one strict hop.
    Nothing in it comes from the service. *host* must be an IPv4 literal
    (the sandbox network's proxy address is IPv4); anything else is refused."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if not isinstance(address, ipaddress.IPv4Address):
        raise ValueError("the egress proxy host of a service sandbox must be an IPv4 literal")
    return (
        "strict_chain\n"
        "proxy_dns\n"
        "remote_dns_subnet 224\n"
        "tcp_read_time_out 15000\n"
        "tcp_connect_time_out 8000\n"
        # Loopback never goes through the proxy: a call reaches a daemon of its service, and a
        # daemon reaches itself, directly (names and everything else still go to the proxy).
        "localnet 127.0.0.0/255.0.0.0\n"
        # The proxy itself: a client that talks to it directly (the proxy variables) is not
        # tunnelled through it a second time.
        f"localnet {host}/255.255.255.255\n"
        "[ProxyList]\n"
        f"http {host} {port}\n"
    ).encode()


class CallUidPool:
    """The uids a call may run as. Hands out the LEAST recently released free
    one, so a uid sits idle as long as possible between two calls.

    Invariant: every uid of the pool is in exactly one of free, in use or
    quarantined - no operation can put one in two places, so no two holders
    ever share a uid (they could read each other's credential)."""

    def __init__(self, low: int = SERVICE_CALL_UID_MIN, high: int = SERVICE_CALL_UID_MAX) -> None:
        if not 0 < low <= high:
            raise ValueError("a uid pool needs 0 < low <= high")
        self._all = frozenset(range(low, high + 1))
        # An ordered set (dict keys): the front is the least recently released.
        self._free: dict[int, None] = dict.fromkeys(range(low, high + 1))
        self._in_use: set[int] = set()
        # uid -> the sandbox whose cleanup of it failed.
        self._quarantined: dict[int, str] = {}

    def acquire(self) -> int | None:
        for uid in self._free:
            del self._free[uid]
            self._in_use.add(uid)
            return uid
        return None

    def take(self, uid: int) -> bool:
        """Claim a specific free uid (the adoption cleans one while nobody
        else may hold it). False when it is not free."""
        if uid not in self._free:
            return False
        del self._free[uid]
        self._in_use.add(uid)
        return True

    def release(self, uid: int) -> None:
        """Hand a uid in use back; anything else (free, quarantined, unknown)
        is ignored."""
        if uid in self._in_use:
            self._in_use.discard(uid)
            self._free[uid] = None

    def quarantine(self, uid: int, sandbox_id: str) -> None:
        """Take *uid* out of circulation (whether it was in use or still
        free: a leftover found before it was ever handed out)."""
        if uid not in self._all:
            return
        self._free.pop(uid, None)
        self._in_use.discard(uid)
        self._quarantined[uid] = sandbox_id

    def forget_sandbox(self, sandbox_id: str) -> None:
        """The sandbox is gone, and with it whatever its failed cleanups left."""
        for uid in [u for u, sid in self._quarantined.items() if sid == sandbox_id]:
            del self._quarantined[uid]
            self._free[uid] = None

    @property
    def quarantined(self) -> frozenset[int]:
        return frozenset(self._quarantined)

    @property
    def in_use(self) -> frozenset[int]:
        return frozenset(self._in_use)

    @property
    def free(self) -> frozenset[int]:
        return frozenset(self._free)

    def invariant_holds(self) -> bool:
        parts = (set(self._free), self._in_use, set(self._quarantined))
        total = sum(len(part) for part in parts)
        return total == len(self._all) and set().union(*parts) == self._all


class ServiceCallBook:
    """Per-sandbox call state; see the module docstring."""

    def __init__(self) -> None:
        self._in_flight: dict[str, int] = {}
        # Calls that were admitted but wait for the sandbox's daemons: not running yet, so not
        # counted against the limit, but the sandbox is busy for its idle expiry.
        self._waiting: dict[str, int] = {}
        self._failures: dict[str, int] = {}
        self._clean: dict[str, set[int]] = {}

    def reserve(self, sandbox_id: str, limit: int) -> bool:
        """Count a call in, unless *limit* are already running."""
        running = self._in_flight.get(sandbox_id, 0)
        if running >= limit:
            return False
        self._in_flight[sandbox_id] = running + 1
        return True

    def finish(self, sandbox_id: str) -> None:
        running = self._in_flight.get(sandbox_id, 0) - 1
        if running > 0:
            self._in_flight[sandbox_id] = running
        else:
            self._in_flight.pop(sandbox_id, None)

    def in_flight(self, sandbox_id: str) -> int:
        return self._in_flight.get(sandbox_id, 0)

    def wait_begin(self, sandbox_id: str) -> None:
        self._waiting[sandbox_id] = self._waiting.get(sandbox_id, 0) + 1

    def wait_end(self, sandbox_id: str) -> None:
        waiting = self._waiting.get(sandbox_id, 0) - 1
        if waiting > 0:
            self._waiting[sandbox_id] = waiting
        else:
            self._waiting.pop(sandbox_id, None)

    def busy(self, sandbox_id: str) -> bool:
        """Work is running in the sandbox, or a call waits there for its daemons: only its max
        lifetime may end it, never the idle window."""
        return self._in_flight.get(sandbox_id, 0) > 0 or self._waiting.get(sandbox_id, 0) > 0

    def cleanup_failed(self, sandbox_id: str) -> int:
        """Record a failed cleanup; the consecutive count so far."""
        self._failures[sandbox_id] = self._failures.get(sandbox_id, 0) + 1
        return self._failures[sandbox_id]

    def cleanup_succeeded(self, sandbox_id: str) -> None:
        self._failures.pop(sandbox_id, None)

    def is_clean(self, sandbox_id: str, uid: int) -> bool:
        return uid in self._clean.get(sandbox_id, ())

    def mark_clean(self, sandbox_id: str, uid: int) -> None:
        self._clean.setdefault(sandbox_id, set()).add(uid)

    def mark_dirty(self, sandbox_id: str, uid: int) -> None:
        """The uid is about to run something: until a cleanup succeeds, any
        path that misses the cleanup falls back to a first-use one."""
        self._clean.get(sandbox_id, set()).discard(uid)

    def forget(self, sandbox_id: str) -> None:
        self._in_flight.pop(sandbox_id, None)
        self._waiting.pop(sandbox_id, None)
        self._failures.pop(sandbox_id, None)
        self._clean.pop(sandbox_id, None)
