"""The sandbox lease: the runner's own safety net.

Pure decisions, no Docker. A sandbox carries its lease as labels —
`collhive.idle_ttl`, `collhive.max_lifetime` (seconds) and `collhive.created_at`
(epoch seconds) — set once at create (labels are immutable on a running
container). The last-use time lives in the runner's memory (`LeaseBook`):
every exec, file operation and heartbeat renews it. After a runner restart
every surviving sandbox gets one fresh idle window from the restart (its
last use is unknown), but `max_lifetime` is absolute from `created_at`, so
nothing outlives it whatever the heartbeats say.

The same book remembers when each `collhive-env` image was last seen in use,
for the image prune.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from backend.constants import (
    ENVIRONMENT_LABEL_CREATED_AT,
    ENVIRONMENT_LABEL_IDLE_TTL,
    ENVIRONMENT_LABEL_MAX_LIFETIME,
)

Clock = Callable[[], float]


@dataclass(frozen=True)
class Lease:
    idle_ttl: int
    max_lifetime: int
    created_at: int

    @property
    def deadline(self) -> float:
        """When the sandbox goes, used or not."""
        return float(self.created_at + self.max_lifetime)


def lease_from_labels(labels: Mapping[str, str] | None) -> Lease | None:
    """The lease a sandbox's labels carry, or None when they are missing or
    malformed (such a sandbox has no valid lease and is swept)."""
    labels = labels or {}
    try:
        lease = Lease(
            idle_ttl=int(labels[ENVIRONMENT_LABEL_IDLE_TTL]),
            max_lifetime=int(labels[ENVIRONMENT_LABEL_MAX_LIFETIME]),
            created_at=int(labels[ENVIRONMENT_LABEL_CREATED_AT]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    if lease.idle_ttl <= 0 or lease.max_lifetime <= 0:
        return None
    return lease


class LeaseBook:
    """Last use of each sandbox and each image, in this runner's memory."""

    def __init__(self, clock: Clock = time.time) -> None:
        self.clock = clock
        self.started_at = clock()
        self._last_used: dict[str, float] = {}
        self._image_last_used: dict[str, float] = {}

    def renew(self, sandbox_id: str) -> float:
        now = self.clock()
        self._last_used[sandbox_id] = now
        return now

    def forget(self, sandbox_id: str) -> None:
        self._last_used.pop(sandbox_id, None)

    def last_used(self, sandbox_id: str, lease: Lease) -> float:
        # Unknown here (created before this runner started): its last use
        # was no earlier than its creation or this runner's start.
        return self._last_used.get(sandbox_id, max(float(lease.created_at), self.started_at))

    def expires_at(self, sandbox_id: str, lease: Lease) -> float:
        """When the sandbox goes: idle past its ttl, or its max lifetime."""
        return min(self.last_used(sandbox_id, lease) + lease.idle_ttl, lease.deadline)

    def expired(self, sandbox_id: str, lease: Lease | None, *, busy: bool = False) -> bool:
        """*busy*: work is running in the sandbox (a service call), so only
        its max lifetime ends it, never the idle window."""
        if lease is None:
            return True
        if busy:
            return self.clock() >= lease.deadline
        return self.clock() >= self.expires_at(sandbox_id, lease)

    def image_in_use(self, image_id: str) -> None:
        self._image_last_used[image_id] = self.clock()

    def image_prunable(self, image_id: str, created_at: float, after_seconds: float) -> bool:
        """An unused image goes once it has been unused for *after_seconds*
        (since it was last seen in use, its creation or this runner's start)."""
        last = max(
            created_at, self._image_last_used.get(image_id, self.started_at), self.started_at
        )
        return self.clock() - last >= after_seconds
