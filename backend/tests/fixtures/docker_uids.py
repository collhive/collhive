"""A block of call uids per real-Docker test, so two tests never share a uid.

`RLIMIT_NPROC` counts a uid host-wide (no user-namespace remap), and every `SandboxService` has
its own `CallUidPool` starting at `SERVICE_CALL_UID_MIN`. One runner per host is how CollHive is
deployed, so production never has two pools; the real-Docker tests do - one per test, several
workers at once (and other agents' runs on the same daemon). Two tests' calls then ran as the SAME
uid in different sandboxes and shared one process limit: a fork-bomb test holding the limit left
another test's call unable to fork, which showed as an empty stdout.

Each test claims a block of `BLOCK_SIZE` uids out of the pool's range with a lock file the kernel
releases when the process dies, so claims hold across workers and across separate pytest runs.
"""

from __future__ import annotations

import contextlib
import fcntl
import tempfile
from pathlib import Path

from backend.constants import SERVICE_CALL_UID_MAX, SERVICE_CALL_UID_MIN

BLOCK_SIZE = 20
_BLOCKS = (SERVICE_CALL_UID_MAX - SERVICE_CALL_UID_MIN + 1) // BLOCK_SIZE


class UidBlock:
    """A claimed range of call uids, `low`..`high` inclusive; `release()` frees it."""

    def __init__(self, index: int, handle) -> None:
        self.low = SERVICE_CALL_UID_MIN + index * BLOCK_SIZE
        self.high = self.low + BLOCK_SIZE - 1
        self._handle = handle

    def release(self) -> None:
        if self._handle is not None:
            with contextlib.suppress(OSError):
                self._handle.close()  # closing drops the lock
            self._handle = None


def claim_block() -> UidBlock:
    """The first block no other process holds. Raises when all are taken."""
    directory = Path(tempfile.gettempdir())
    # From the top of the range down: the bottom is what a runner made before this fixture (another
    # branch's run, a `make dev` runner) hands out first. Stays inside 200000..200999, the range
    # the backend hard-codes.
    for index in reversed(range(_BLOCKS)):
        handle = (directory / f"collhive-test-call-uids-{index}.lock").open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            continue
        return UidBlock(index, handle)
    raise RuntimeError("every block of call uids is held by a running test")


# The block of the test running now (set by the autouse fixture in integration/conftest.py).
CURRENT: UidBlock | None = None


def uid_min() -> int:
    """The lowest uid of the running test's block, the first one its calls get."""
    assert CURRENT is not None, "no uid block: the test is not a real-Docker test module"
    return CURRENT.low


def uid_max() -> int:
    """The highest uid of the running test's block."""
    assert CURRENT is not None, "no uid block: the test is not a real-Docker test module"
    return CURRENT.high
