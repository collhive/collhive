"""What the egress proxy tells the backend about the destinations it refused.

A rule in the rules file may carry a `report_key` (a workspace with a site allowlist has its
environment's id). The proxy counts, per key, the host names that rule refused —
`{report_key: {host: {count, first_seen, last_seen}}}` in memory, at most
`EGRESS_REPORT_MAX_HOSTS` hosts per key (the oldest `last_seen` is dropped) and
`EGRESS_REPORT_MAX_KEYS` keys — and, every `EGRESS_REPORT_FLUSH_SECONDS` and only when
something changed, writes them atomically to `EGRESS_REPORTS_FILE` on a volume of its own
(read-write here, read-only on the sandbox runner, which serves the file as it is).

The file holds host names and counts only: no path, no address of the sandbox, no
port, nothing a request carried but the name. It is capped in size
(`EGRESS_REPORTS_FILE_MAX_BYTES`; the oldest hosts go first). Only a plain host name is counted:
an IP literal or anything that does not parse as a name never reaches the file. A write that
fails is one WARNING per change of state, never an error on a connection: the report is
information, the refusal itself already happened.

Format (JSON)::

    {"version": 1,
     "refusals": {"<report_key>": {"cdn.example.com": {"count": 3, "first_seen": 1767000000,
                                                       "last_seen": 1767000300}}}}

`first_seen` / `last_seen` are Unix seconds. Standard library only.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from backend.constants import (
    EGRESS_REPORT_MAX_HOSTS,
    EGRESS_REPORT_MAX_KEYS,
    EGRESS_REPORTS_FILE,
    EGRESS_REPORTS_FILE_MAX_BYTES,
    EGRESS_REPORTS_FILE_VERSION,
)
from backend.egress_proxy.rules_file import atomic_write
from backend.egress_proxy.sandbox_rules import normalise_host, numeric_ipv4

logger = logging.getLogger("backend.egress_proxy")


def _is_name(host: str) -> bool:
    if ":" in host or numeric_ipv4(host) is not None:
        return False
    return normalise_host(host) == host


def _entry_size(host: str, entry: dict[str, int]) -> int:
    """The bytes one host certainly saves when cut: `"host":{...}` (its comma may stay)."""
    return (
        len(json.dumps(host))
        + len(json.dumps(entry, separators=(",", ":"), sort_keys=True))
        + 1  # the colon
    )


class RefusalReport:
    """The in-memory counters and their file."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        max_hosts: int = EGRESS_REPORT_MAX_HOSTS,
        max_keys: int = EGRESS_REPORT_MAX_KEYS,
        max_bytes: int = EGRESS_REPORTS_FILE_MAX_BYTES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path or Path(EGRESS_REPORTS_FILE)
        self._max_hosts = max_hosts
        self._max_keys = max_keys
        self._max_bytes = max_bytes
        self._clock = clock
        self._counts: dict[str, dict[str, dict[str, int]]] = {}
        self._dirty = False
        self._failed: str | None = None

    def record(self, key: str, host: str) -> None:
        """Count one refusal of *host* under *key* (not counted unless a plain host name)."""
        name = normalise_host(host)
        if name is None or not _is_name(name):
            return
        now = int(self._clock())
        hosts = self._counts.get(key)
        if hosts is None:
            if len(self._counts) >= self._max_keys:
                oldest = min(self._counts, key=lambda k: self._newest(self._counts[k]))
                del self._counts[oldest]
            hosts = self._counts[key] = {}
        entry = hosts.get(name)
        if entry is None:
            if len(hosts) >= self._max_hosts:
                del hosts[min(hosts, key=lambda h: hosts[h]["last_seen"])]
            hosts[name] = {"count": 1, "first_seen": now, "last_seen": now}
        else:
            entry["count"] += 1
            entry["last_seen"] = now
        self._dirty = True

    @staticmethod
    def _newest(hosts: dict[str, dict[str, int]]) -> int:
        return max((h["last_seen"] for h in hosts.values()), default=0)

    def document(self) -> bytes:
        """The file's content, trimmed (oldest hosts first) to the size cap. Linear: each entry's
        serialised size is computed once and the oldest are cut until the total fits, never by
        re-serialising the whole report after each cut."""
        refusals: dict[str, Any] = {k: dict(v) for k, v in self._counts.items()}

        def dump(body: dict[str, Any]) -> bytes:
            return json.dumps(
                {"version": EGRESS_REPORTS_FILE_VERSION, "refusals": body},
                separators=(",", ":"),
                sort_keys=True,
            ).encode()

        content = dump(refusals)
        if len(content) <= self._max_bytes:
            return content
        # An entry's bytes: its host name, its counters and the two separators. The total is only
        # ever over-counted (a comma or a key's own bytes stay in it after a cut), so the result
        # fits; it may drop an entry more than strictly needed.
        entries = sorted(
            (
                (hosts_entry["last_seen"], key, host, _entry_size(host, hosts_entry))
                for key, hosts in refusals.items()
                for host, hosts_entry in hosts.items()
            ),
            key=lambda e: e[0],
        )
        total = len(content)
        for _last_seen, key, host, size in entries:
            if total <= self._max_bytes:
                break
            del refusals[key][host]
            total -= size
        return dump({k: v for k, v in refusals.items() if v})

    def flush(self) -> bool:
        """Write the file when something changed since the last write. True when it wrote.
        Never raises: a failure is one WARNING per change of state and is retried next time."""
        if not self._dirty:
            return False
        try:
            atomic_write(self.path, self.document())
        except OSError as exc:
            state = f"{exc.strerror or exc}"
            if state != self._failed:
                logger.warning(
                    "egress refusal report could not be written (%s); retrying",
                    state,
                    extra={"path": str(self.path)},
                )
                self._failed = state
            return False
        self._dirty = False
        self._failed = None
        return True
