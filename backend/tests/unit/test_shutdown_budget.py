"""The process shutdown time budget stays under Docker's default 10s
`stop_grace_period`.

Run as TWO SEQUENTIAL `LOOP_SHUTDOWN_TIMEOUT_SECONDS`-bounded phases, the
bounded loop-wait and the bounded in-flight-run-cancel would total 3s + 3s +
1s + the 5s drain = 12s, two seconds OVER the 10s default — a slow shutdown
could get SIGKILLed mid-drain. Hence both are folded into ONE shared bounded
phase (see `backend/main.py`'s lifespan and
`backend/worker.py::_run`, both of which now cancel loops AND in-flight
runs together and fold them into a single `asyncio.wait(...)`).

This test pins the arithmetic directly so a future change to any of
these constants that breaks it fails loudly here, not by causing an intermittent
SIGKILL-mid-shutdown incident in production.
"""

from __future__ import annotations

from backend.constants import (
    AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS,
    LOOP_SHUTDOWN_TIMEOUT_SECONDS,
    PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS,
)

_DOCKER_DEFAULT_STOP_GRACE_PERIOD_SECONDS = 10


def test_shutdown_budget_stays_under_docker_grace_period():
    total = (
        LOOP_SHUTDOWN_TIMEOUT_SECONDS
        + PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS
        + AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS
    )
    # +1s headroom for stop_bus()/dispose_engine()/uvicorn's own exit, matching the
    # bare `assert` already enforced at import time in backend/constants.py
    # — this test is the REAL gate (survives `python -O`); that assert is
    # a fast-fail during development.
    assert total + 1 <= _DOCKER_DEFAULT_STOP_GRACE_PERIOD_SECONDS, (
        f"LOOP_SHUTDOWN_TIMEOUT_SECONDS ({LOOP_SHUTDOWN_TIMEOUT_SECONDS}) + "
        f"PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS ({PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS}) + "
        f"AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS ({AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS}) + 1s "
        f"headroom exceeds Docker's {_DOCKER_DEFAULT_STOP_GRACE_PERIOD_SECONDS}s default "
        f"stop_grace_period — a slow shutdown risks a SIGKILL mid-drain. This must stay "
        f"ONE shared bounded phase for loops+in-flight-runs, not two sequential ones "
        f"(see backend/main.py's lifespan and backend/worker.py::_run)."
    )


def test_shutdown_budget_matches_the_documented_nine_seconds():
    """Pins the SPECIFIC documented numbers (3s + 1s + 5s = 9s), not just "under
    10s" — a silent creep to, say, 4s + 5s (still under 10 with the +1s
    headroom check above) would still contradict DEPLOYMENT.md's and
    ARCHITECTURE.md's own stated 9s worst-case budget without this."""
    assert LOOP_SHUTDOWN_TIMEOUT_SECONDS == 3.0
    assert PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS == 1.0
    assert AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS == 5.0
