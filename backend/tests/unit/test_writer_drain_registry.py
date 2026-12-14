"""The `_pending_writes` registry stays bounded — it must not grow unbounded.

`writer.py`'s own comment claims
the module-level `_pending_writes` set "never grows unbounded across the
process's lifetime" because each tracked task's done-callback discards it
on completion — but nothing pinned that. Deleting the
`task.add_done_callback(_pending_writes.discard)` line left the whole
existing suite green (mutation-proofed: this file pins it).

Pure `asyncio` unit test — no database. The real `_insert_*` primitives are
monkeypatched to an instant no-op so this exercises the REGISTRY's own
bookkeeping (add on schedule, discard on completion), not Postgres.
"""

import uuid

import pytest

import backend.telemetry.writer as writer
from backend.db.constants import AuditStatus

_WRITE_COUNT = 10_000


@pytest.mark.asyncio
async def test_pending_set_stays_bounded_under_many_writes(monkeypatch):
    async def _instant_noop(**kwargs):
        return None

    monkeypatch.setattr(writer, "_insert_audit_event", _instant_noop)

    # A DELTA, not an absolute `== set()` precondition —
    # some other, unrelated task already sitting in the registry (e.g. a
    # foreign-loop leak, see writer.py's own docstring) is not this
    # test's concern and must not make it spuriously fail. What matters is
    # that THIS test's own _WRITE_COUNT scheduled tasks are gone after the
    # drain, regardless of what else the registry happens to hold.
    baseline = set(writer._pending_writes)

    for _ in range(_WRITE_COUNT):
        writer.write_audit_event(
            user_id=uuid.uuid4(),
            user_role="engineer",
            status=AuditStatus.SUCCESS,
        )

    scheduled = writer._pending_writes - baseline
    assert len(scheduled) == _WRITE_COUNT, (
        f"expected {_WRITE_COUNT} newly-tracked tasks, found {len(scheduled)} — "
        "did write_audit_event stop registering every create_task call?"
    )

    waited = await writer.drain_pending_writes(timeout=30.0)

    assert waited >= _WRITE_COUNT
    remaining = writer._pending_writes - baseline
    assert remaining == set(), (
        f"{len(remaining)} of the {_WRITE_COUNT} tasks THIS TEST scheduled are "
        "still in the registry after every one of them completed — the "
        "done-callback that discards a finished task from _pending_writes is "
        "not doing its job"
    )


@pytest.mark.asyncio
async def test_pending_set_shrinks_across_multiple_waves(monkeypatch):
    """Not just "empty once at the very end" — the set must shrink back down
    between waves too, i.e. it's genuinely bounded, not merely reset by the
    final `drain_pending_writes()` call happening to sweep everything."""

    async def _instant_noop(**kwargs):
        return None

    monkeypatch.setattr(writer, "_insert_audit_event", _instant_noop)

    # Measure the delta this test itself causes, not the
    # registry's absolute size — see the sibling test above for why.
    baseline_size = len(writer._pending_writes)

    deltas_after_each_wave = []
    for _wave in range(5):
        for _ in range(2_000):
            writer.write_audit_event(
                user_id=uuid.uuid4(),
                user_role="engineer",
                status=AuditStatus.SUCCESS,
            )
        await writer.drain_pending_writes(timeout=30.0)
        deltas_after_each_wave.append(len(writer._pending_writes) - baseline_size)

    assert deltas_after_each_wave == [0, 0, 0, 0, 0], (
        f"registry size (relative to this test's own baseline) after each of 5 "
        f"waves of 2000 writes was {deltas_after_each_wave}, expected all zero — "
        "see test_pending_set_stays_bounded_under_many_writes for the mechanism"
    )
