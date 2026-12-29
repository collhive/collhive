"""The shared egress rules file (decision 2026-10-29).

The sandbox runner writes it, the proxy reads it. No control port, no token:
a file on a volume that is read-write on the runner and read-only on the
proxy (`docker-compose.prod.yml`, path `EGRESS_RULES_FILE`).

Format (JSON, no secrets, mode 0644)::

    {"version": 1,
     "denied_networks": ["10.213.0.0/16", "172.18.0.0/16", ...],
     "rules": {"10.213.0.8/29": {"kind": "public_web"},
               "10.213.0.16/29": {"kind": "allowlist", "entries": ["db.corp:5432"]}}}

`rules` is keyed by each sandbox network's subnet; a connection's source
address picks its rule by subnet membership. `denied_networks` is the
sandbox pool plus the subnet of every Docker network on the host that is not
a per-sandbox one: even a listed `host:port` can never reach them.

Writing (`write_rules_file`) is always atomic: a temp file in the same
directory, `fsync`, `rename`. Reading (`RulesFile`) checks the file's
identity (inode, size, mtime) on every new connection and re-reads only when
it changed. It fails CLOSED: a missing, unreadable, oversized or invalid
file means every connection is refused, one WARNING per change of state; no
"last good" copy is ever kept, so a reused /29 can never inherit a removed
sandbox's rule. A source with no rule is refused.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from backend.constants import (
    EGRESS_RULES_FILE_MAX_BYTES,
    EGRESS_RULES_FILE_VERSION,
)
from backend.egress_proxy.sandbox_rules import (
    EgressRule,
    Network,
    RuleError,
    parse_network,
    rule_from_json,
)

logger = logging.getLogger("backend.egress_proxy")


@dataclass(frozen=True)
class RulesDocument:
    denied_networks: tuple[Network, ...]
    rules: tuple[tuple[Network, EgressRule], ...]

    def rule_for(self, source: str) -> EgressRule | None:
        try:
            address = ip_address(source)
        except ValueError:
            return None
        if getattr(address, "ipv4_mapped", None) is not None:
            address = address.ipv4_mapped  # type: ignore[union-attr]
        for network, rule in self.rules:
            if address in network:
                return rule
        return None


def parse_document(raw: bytes | str) -> RulesDocument:
    """The document in *raw*; `RuleError` (a ValueError) on any problem."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise RuleError(f"not valid JSON ({exc})") from exc
    if not isinstance(data, dict) or data.get("version") != EGRESS_RULES_FILE_VERSION:
        raise RuleError(f"not a version {EGRESS_RULES_FILE_VERSION} rules document")
    denied = data.get("denied_networks")
    rules = data.get("rules")
    if not isinstance(denied, list) or not isinstance(rules, dict):
        raise RuleError("'denied_networks' must be a list and 'rules' an object")
    return RulesDocument(
        denied_networks=tuple(parse_network(item) for item in denied),
        rules=tuple(
            (parse_network(subnet), rule_from_json(rule)) for subnet, rule in rules.items()
        ),
    )


def serialise_document(
    denied_networks: Iterable[str | Network], rules: Mapping[str, EgressRule]
) -> bytes:
    document: dict[str, Any] = {
        "version": EGRESS_RULES_FILE_VERSION,
        "denied_networks": sorted({str(network) for network in denied_networks}),
        "rules": {subnet: rule.to_json() for subnet, rule in sorted(rules.items())},
    }
    return json.dumps(document, separators=(",", ":")).encode()


def write_rules_file(path: Path, content: bytes) -> None:
    """Replace the file atomically: write a temp file beside it, fsync, then
    rename over it; mode 0644. Raises OSError (nothing half-written is ever
    visible at *path*)."""
    if len(content) > EGRESS_RULES_FILE_MAX_BYTES:
        raise OSError(f"the rules document is over {EGRESS_RULES_FILE_MAX_BYTES} bytes")
    atomic_write(path, content)


def atomic_write(path: Path, content: bytes) -> None:
    """The atomic replace behind `write_rules_file` (and the proxy's refusal report): a temp
    file beside *path*, `fsync`, `rename`; mode 0644; the directory is created when missing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    with contextlib.suppress(OSError):  # best effort: make the rename durable
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


class RulesSource(Protocol):
    """What the proxy asks per new connection (a test seam: the real one is
    `RulesFile`)."""

    def current(self) -> RulesDocument | None:
        """The document in force, or None: every connection is refused."""


class RulesFile:
    """Reads the rules file, re-reading it only when its identity changed."""

    def __init__(self, path: Path, *, max_bytes: int = EGRESS_RULES_FILE_MAX_BYTES) -> None:
        self.path = path
        self._max_bytes = max_bytes
        self._identity: tuple[int, int, int] | None = None
        self._document: RulesDocument | None = None
        self._state: str | None = None  # the last logged state
        # The loaded file stays open while it is current, so its inode cannot
        # be reused by the next atomic replace (which would let a new file
        # look unchanged); a newer load closes it.
        self._handle: BinaryIO | None = None

    def current(self) -> RulesDocument | None:
        try:
            stat = os.stat(self.path)
        except OSError as exc:
            return self._fail(None, f"missing or unreadable ({exc.strerror or exc})")
        identity = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if identity == self._identity:
            return self._document
        if stat.st_size > self._max_bytes:
            return self._fail(identity, f"over {self._max_bytes} bytes")
        try:
            handle = open(self.path, "rb")  # noqa: SIM115 - kept open, see __init__
        except OSError as exc:
            return self._fail(None, f"unreadable ({exc.strerror or exc})")
        try:
            opened = os.fstat(handle.fileno())
            identity = (opened.st_ino, opened.st_size, opened.st_mtime_ns)
            raw = handle.read(self._max_bytes + 1)
        except OSError as exc:
            handle.close()
            return self._fail(None, f"unreadable ({exc.strerror or exc})")
        self.close()
        self._handle = handle
        if len(raw) > self._max_bytes:
            return self._fail(identity, f"over {self._max_bytes} bytes")
        try:
            document = parse_document(raw)
        except RuleError as exc:
            return self._fail(identity, f"invalid ({exc})")
        self._identity, self._document = identity, document
        if self._state != "ok":
            logger.info(
                "egress rules file loaded",
                extra={"path": str(self.path), "rules": len(document.rules)},
            )
            self._state = "ok"
        return document

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def _fail(self, identity: tuple[int, int, int] | None, reason: str) -> None:
        """Fail closed: no document at all, and one WARNING per change of state."""
        self._identity, self._document = identity, None
        state = f"refusing:{reason}"
        if state != self._state:
            logger.warning(
                "egress rules file %s: every connection is refused until it is fixed",
                reason,
                extra={"path": str(self.path)},
            )
            self._state = state
        return None


__all__ = [
    "RulesDocument",
    "RulesFile",
    "RulesSource",
    "atomic_write",
    "parse_document",
    "serialise_document",
    "write_rules_file",
]
