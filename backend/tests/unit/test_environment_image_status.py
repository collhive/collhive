"""`image_status` — an environment's image state for its current hash
(`backend/services/environment_builds.py`). Pure:
builds are plain objects with the `environment_builds` attributes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.services.environment_builds import image_status

CURRENT, OLD = "c" * 64, "0" * 64
T0 = datetime(2026, 10, 13, tzinfo=UTC)


def _build(hash_, status, *, at=0, removed=False):
    finished = None if status in ("queued", "running") else T0 + timedelta(minutes=at)
    return SimpleNamespace(
        image_hash=hash_,
        status=status,
        created_at=T0 + timedelta(minutes=at),
        finished_at=finished,
        image_removed_at=T0 if removed else None,
    )


@pytest.mark.parametrize(
    ("builds", "expected"),
    [
        ([], "none"),
        ([_build(CURRENT, "queued")], "building"),
        ([_build(CURRENT, "running")], "building"),
        ([_build(CURRENT, "succeeded")], "ready"),
        # A rebuild of the ready hash reports building.
        ([_build(CURRENT, "succeeded"), _build(CURRENT, "queued", at=1)], "building"),
        # A failed rebuild leaves the earlier image of this hash in place.
        ([_build(CURRENT, "succeeded"), _build(CURRENT, "failed", at=1)], "ready"),
        ([_build(CURRENT, "failed")], "failed"),
        # Its image was removed (a newer definition succeeded meanwhile).
        ([_build(CURRENT, "succeeded", removed=True)], "none"),
        ([_build(OLD, "succeeded")], "stale"),
        ([_build(OLD, "succeeded"), _build(CURRENT, "failed", at=1)], "failed"),
        ([_build(OLD, "succeeded"), _build(CURRENT, "queued", at=1)], "building"),
        ([_build(OLD, "succeeded", removed=True)], "none"),
        ([_build(OLD, "failed")], "none"),
        ([_build(CURRENT, "failed"), _build(CURRENT, "succeeded", at=1)], "ready"),
    ],
)
def test_image_status(builds, expected):
    assert image_status(CURRENT, builds) == expected
    assert image_status(CURRENT, list(reversed(builds))) == expected  # any order


# --- the build a new session starts on -------------------------------


def _b(hash_, status, minute, *, removed=False):
    return SimpleNamespace(
        image_hash=hash_,
        status=status,
        image_removed_at=datetime(2026, 1, 1, tzinfo=UTC) if removed else None,
        finished_at=None
        if status in ("queued", "running")
        else datetime(2026, 1, 1, 0, minute, tzinfo=UTC),
        created_at=datetime(2026, 1, 1, 0, minute, tzinfo=UTC),
    )


def test_the_current_hashs_succeeded_build_wins():
    from backend.services.environment_builds import select_active_build

    old, new = _b("old", "succeeded", 1), _b("new", "succeeded", 5)
    assert select_active_build("new", [old, new]) == (new, False)


@pytest.mark.parametrize("newest", ["failed", "queued", "running"])
def test_a_failed_queued_or_running_build_falls_back_to_the_newest_succeeded(newest):
    from backend.services.environment_builds import select_active_build

    older, old, current = _b("a", "succeeded", 1), _b("b", "succeeded", 3), _b("c", newest, 6)
    assert select_active_build("c", [current, older, old]) == (old, True)


def test_a_removed_image_is_not_a_fallback_and_no_success_means_none():
    from backend.services.environment_builds import select_active_build

    assert select_active_build(
        "c", [_b("a", "succeeded", 1, removed=True), _b("c", "failed", 2)]
    ) == (
        None,
        False,
    )
    assert select_active_build("c", []) == (None, False)
    gone, kept = _b("c", "succeeded", 4, removed=True), _b("a", "succeeded", 1)
    assert select_active_build("c", [gone, kept]) == (kept, True)
