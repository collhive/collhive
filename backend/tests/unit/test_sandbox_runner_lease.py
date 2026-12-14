"""The sandbox lease's decisions — pure, no Docker."""

from __future__ import annotations

import pytest

from backend.sandbox_runner.lease import Lease, LeaseBook, lease_from_labels

LABELS = {
    "collhive.idle_ttl": "900",
    "collhive.max_lifetime": "7200",
    "collhive.created_at": "1000",
}


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_the_lease_comes_from_the_labels():
    assert lease_from_labels(LABELS) == Lease(idle_ttl=900, max_lifetime=7200, created_at=1000)
    assert Lease(900, 7200, 1000).deadline == 8200


@pytest.mark.parametrize(
    "labels",
    [
        None,
        {},
        {**LABELS, "collhive.idle_ttl": "soon"},
        {k: v for k, v in LABELS.items() if k != "collhive.max_lifetime"},
        {**LABELS, "collhive.idle_ttl": "0"},
        {**LABELS, "collhive.max_lifetime": "-5"},
    ],
)
def test_missing_or_malformed_labels_are_no_lease(labels):
    assert lease_from_labels(labels) is None


def test_no_lease_is_always_expired():
    assert LeaseBook(Clock(0)).expired("x", None) is True


def test_idle_past_the_ttl_expires_and_use_renews():
    clock = Clock(1000)
    book = LeaseBook(clock)
    lease = Lease(idle_ttl=900, max_lifetime=7200, created_at=1000)
    book.renew("s")
    clock.now = 1899
    assert not book.expired("s", lease)
    book.renew("s")  # an exec, a file operation or a heartbeat
    clock.now = 2700
    assert not book.expired("s", lease)
    clock.now = 2799
    assert book.expired("s", lease)


def test_max_lifetime_wins_whatever_the_heartbeats_say():
    clock = Clock(1000)
    book = LeaseBook(clock)
    lease = Lease(idle_ttl=900, max_lifetime=3000, created_at=1000)
    for now in range(1000, 4000, 300):
        clock.now = now
        book.renew("s")
        assert not book.expired("s", lease)
    clock.now = 4000
    book.renew("s")
    assert book.expired("s", lease)
    assert book.expires_at("s", lease) == 4000


def test_after_a_restart_a_sandbox_gets_one_idle_window_from_the_restart():
    """Its last use is unknown, so it is no earlier than the runner's start."""
    lease = Lease(idle_ttl=900, max_lifetime=86400, created_at=0)
    clock = Clock(50_000)  # the runner (re)started long after the create
    book = LeaseBook(clock)
    assert book.last_used("s", lease) == 50_000
    clock.now = 50_899
    assert not book.expired("s", lease)
    clock.now = 50_900
    assert book.expired("s", lease)


def test_forget_drops_the_last_use():
    clock = Clock(1000)
    book = LeaseBook(clock)
    lease = Lease(idle_ttl=900, max_lifetime=7200, created_at=1000)
    clock.now = 1500
    book.renew("s")
    book.forget("s")
    assert book.last_used("s", lease) == 1000


def test_an_image_is_prunable_only_after_going_unused_for_the_window():
    clock = Clock(100)
    book = LeaseBook(clock)
    week = 7 * 86400
    clock.now = 100 + week - 1
    assert not book.image_prunable("img", created_at=0, after_seconds=week)
    clock.now = 100 + week
    assert book.image_prunable("img", created_at=0, after_seconds=week)
    book.image_in_use("img")  # seen in use now: a fresh window
    assert not book.image_prunable("img", created_at=0, after_seconds=week)
    clock.now += week
    assert book.image_prunable("img", created_at=0, after_seconds=week)
