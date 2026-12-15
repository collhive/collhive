"""Which daemons of a service CollHive has given up on.

A daemon's restarts run out inside the runner (`exhausted`, see ``sandbox_runner.service_daemons``).
What CollHive does about it is decided here, per service and per revision, because it must outlive
the container it ends (``services.daemon_state``, migration 0209: ``{revision_id: {daemon name:
{"replaced_at", "failed_at"}}}``, ISO times). It is per revision because a try-it of a draft
revision runs its own containers beside the published revision's: one revision's daemon running
out must never count for another's. The rule:

1. First time: the container is removed, so the next call gets a fresh one (``replace``).
2. It runs out again in that fresh container: the daemon is ``failed`` for the service. No more
   containers are replaced for it; calls run without it (the runner is told to skip it).
3. ``failed`` ends after ``SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS``, when a new revision is
   published (the state of the new revision is empty) or when an admin restarts it
   (``reset_daemon_failures``, every revision). The one replacement counts for the same window.

``decide`` is the whole rule and touches nothing; the functions below only keep its answer. Every
write drops the state of revisions that are neither the published one nor touched within
``SERVICE_DAEMON_STATE_KEEP_SECONDS`` (a draft that was tried once must not stay forever).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select, update

from backend.constants import (
    SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS,
    SERVICE_DAEMON_STATE_KEEP_SECONDS,
)
from backend.db.models.services import Service
from backend.services._session import session

Action = Literal["replace", "failed", "already_failed"]

_COOLDOWN = timedelta(seconds=SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS)
_KEEP = timedelta(seconds=SERVICE_DAEMON_STATE_KEEP_SECONDS)


def _time(entry: dict[str, Any], key: str) -> datetime | None:
    raw = entry.get(key)
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _current(entry: Any, now: datetime) -> tuple[datetime | None, datetime | None]:
    """``(replaced_at, failed_at)`` of *entry* that still count: inside the window."""
    if not isinstance(entry, dict):
        return None, None
    replaced, failed = _time(entry, "replaced_at"), _time(entry, "failed_at")
    return (
        replaced if replaced is not None and now - replaced < _COOLDOWN else None,
        failed if failed is not None and now - failed < _COOLDOWN else None,
    )


def decide(
    entry: Any, *, container_started_at: datetime, now: datetime
) -> tuple[Action, dict[str, Any]]:
    """What to do about a daemon `exhausted` in a container started at *container_started_at*,
    and the entry to keep. ``replace``: remove this container. ``failed``: it ran out in the
    container the replacement made; give up on it. ``already_failed``: it is given up on.
    *entry*: what is kept for this daemon of this revision (None: nothing)."""
    replaced, failed = _current(entry, now)
    if failed is not None:
        return "already_failed", dict(entry)
    if replaced is not None and container_started_at < replaced:
        # A report from the container that was already replaced (a call that still held it): it
        # says nothing about the fresh one, so the stored entry stays and the call, which is
        # refused, retries in the fresh container.
        return "replace", dict(entry)
    if replaced is not None:
        return "failed", {"replaced_at": replaced.isoformat(), "failed_at": now.isoformat()}
    return "replace", {"replaced_at": now.isoformat(), "failed_at": None}


def _of_revision(state: Any, revision_id: UUID | str | None) -> dict[str, Any]:
    if not isinstance(state, dict):
        return {}
    names = state.get(str(revision_id))
    return names if isinstance(names, dict) else {}


def failed_in(state: Any, revision_id: UUID | str | None, now: datetime) -> frozenset[str]:
    """The daemon names *state* gives up on for *revision_id* at *now*."""
    return frozenset(
        name
        for name, entry in _of_revision(state, revision_id).items()
        if _current(entry, now)[1] is not None
    )


def _last_event(names: Any) -> datetime | None:
    times = [
        t
        for entry in (names.values() if isinstance(names, dict) else ())
        if isinstance(entry, dict)
        for t in (_time(entry, "replaced_at"), _time(entry, "failed_at"))
        if t is not None
    ]
    return max(times, default=None)


def pruned(state: dict[str, Any], published: UUID | None, now: datetime) -> dict[str, Any]:
    """*state* without the revisions that are neither the published one nor touched within
    ``SERVICE_DAEMON_STATE_KEEP_SECONDS``."""
    out = {}
    for revision, names in state.items():
        last = _last_event(names)
        if revision == str(published) or (last is not None and now - last < _KEEP):
            out[revision] = names
    return out


def failed_until(state: Any, revision_id: UUID | str | None, now: datetime) -> dict[str, datetime]:
    """The daemons *state* gives up on for *revision_id* at *now*, each with when that ends."""
    out: dict[str, datetime] = {}
    for name, entry in _of_revision(state, revision_id).items():
        failed = _current(entry, now)[1]
        if failed is not None:
            out[name] = failed + _COOLDOWN
    return out


@dataclass(frozen=True)
class ExhaustedOutcome:
    """What recording exhausted daemons decided: the container is to be removed (*replace*),
    and every daemon that is now given up on (*failed*, to be skipped by calls)."""

    replace: bool
    failed: frozenset[str]


async def failed_daemons(
    service_id: UUID, revision_id: UUID | None, now: datetime | None = None
) -> frozenset[str]:
    """The daemons calls of *revision_id* skip right now (*now*: the database's time)."""
    async with session() as db:
        state = (
            await db.execute(select(Service.daemon_state).where(Service.id == service_id))
        ).scalar_one_or_none()
    return failed_in(state, revision_id, now or datetime.now(UTC))


async def failed_marks(
    service_id: UUID, revision_id: UUID | None, now: datetime | None = None
) -> dict[str, datetime]:
    """What ``failed_daemons`` names, each with the time its give-up ends (the admin's page)."""
    async with session() as db:
        state = (
            await db.execute(select(Service.daemon_state).where(Service.id == service_id))
        ).scalar_one_or_none()
    return failed_until(state, revision_id, now or datetime.now(UTC))


async def record_exhausted(
    service_id: UUID,
    revision_id: UUID | None,
    names: list[str],
    *,
    container_started_at: datetime,
    now: datetime | None = None,
) -> ExhaustedOutcome:
    """Decide (``decide``) and keep the answer for each of *names*, under a lock of the service's
    row so two calls that saw the same daemon run out count it once."""
    when = now or datetime.now(UTC)  # callers pass the DATABASE's time: it dated the container
    replace = False
    async with session() as db:
        row = (
            await db.execute(
                select(Service.daemon_state, Service.published_revision_id)
                .where(Service.id == service_id)
                .with_for_update()
            )
        ).one_or_none()
        state, published = (row[0], row[1]) if row is not None else (None, None)
        kept: dict[str, Any] = dict(state) if isinstance(state, dict) else {}
        mine = dict(_of_revision(kept, revision_id))
        for name in names:
            action, entry = decide(
                mine.get(name), container_started_at=container_started_at, now=when
            )
            mine[name] = entry
            replace = replace or action == "replace"
        kept[str(revision_id)] = mine
        kept = pruned(kept, published, when)
        await db.execute(update(Service).where(Service.id == service_id).values(daemon_state=kept))
        await db.commit()
    return ExhaustedOutcome(replace=replace, failed=failed_in(kept, revision_id, when))


async def reset_daemon_failures(service_id: UUID) -> None:
    """Forget every replacement and every give-up of *service_id*, for every revision: its next
    container starts all its daemons and calls wait for them again (the admin's "Restart"). The
    running container is the caller's to end if it should start over at once."""
    async with session() as db:
        await db.execute(update(Service).where(Service.id == service_id).values(daemon_state=None))
        await db.commit()
