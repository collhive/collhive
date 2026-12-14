"""`badge_for` — the test button's badge
(`backend/services/environment_tests.py`). Pure: runs are plain objects
with the `environment_tests` attributes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.services.environment_tests import badge_for

NOW, OLD = "f" * 64, "0" * 64
T0 = datetime(2026, 10, 13, tzinfo=UTC)


def _run(fingerprint, status, *, at=0):
    finished = None if status in ("queued", "running") else T0 + timedelta(minutes=at)
    return SimpleNamespace(
        definition_fingerprint=fingerprint,
        status=status,
        created_at=T0 + timedelta(minutes=at),
        finished_at=finished,
    )


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([], "untested"),
        ([_run(None, "queued")], "untested"),
        ([_run(NOW, "running")], "untested"),
        ([_run(NOW, "passed")], "passed"),
        ([_run(NOW, "failed")], "failed"),
        # The definition changed since the last run: stale, whatever it said.
        ([_run(OLD, "passed")], "stale"),
        ([_run(OLD, "failed")], "stale"),
        # The latest FINISHED run decides; one in flight does not hide it.
        ([_run(NOW, "passed"), _run(NOW, "running", at=1)], "passed"),
        ([_run(NOW, "passed"), _run(NOW, "failed", at=1)], "failed"),
        ([_run(NOW, "failed"), _run(NOW, "passed", at=1)], "passed"),
        ([_run(NOW, "passed"), _run(OLD, "passed", at=1)], "stale"),
        ([_run(OLD, "passed"), _run(NOW, "passed", at=1)], "passed"),
    ],
)
def test_badge(runs, expected):
    assert badge_for(NOW, runs) == expected
    assert badge_for(NOW, list(reversed(runs))) == expected  # any order
