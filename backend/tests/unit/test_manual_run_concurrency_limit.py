"""`RUN_CONCURRENCY_LIMIT` bounds how many manual/webhook runs one process
may have in flight at once (made atomic
under concurrent arrivals).

Hermetic — no live database, no live LLM (mirrors
`test_automation_manual_run.py`'s own harness style: an `AsyncMock`
session, `try_acquire_run_lock`/`release_run_lock` patched so each of the
16 simulated runs is for a DIFFERENT automation instance and therefore
never contends on the PER-AUTOMATION lock — only on the PROCESS-WIDE
`RUN_CONCURRENCY_LIMIT` this file actually tests).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from backend.automations import manual_run
from backend.constants import RUN_CONCURRENCY_LIMIT
from backend.services.errors import InternalStateError, TooManyRunsInFlightError

_MANUAL = "backend.automations.manual_run"


async def _drain(tasks: set[asyncio.Task]) -> None:
    pending = list(tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _fake_instance():
    inst = MagicMock()
    inst.id = uuid4()
    return inst


@pytest.fixture(autouse=True)
def _clean_in_flight():
    """`_in_flight` and `_pending_reservations` are process-global module
    state — never let one test's leftovers (a task this test forgot to
    await/cancel, or a reservation a bug left un-released) corrupt another
    test's count. Asserts both are clean on both sides so a leak fails
    LOUDLY at its source, not as a mysterious off-by-one two tests later."""
    assert manual_run._in_flight == set(), "a previous test leaked an in-flight task"
    assert manual_run._pending_reservations == 0, "a previous test leaked a reservation"
    yield
    manual_run._in_flight.clear()
    manual_run._pending_reservations = 0


@pytest.mark.asyncio
async def test_start_manual_run_raises_when_process_is_at_the_limit():
    """The core mutation-proof scenario: fire RUN_CONCURRENCY_LIMIT + 8
    (16 total) manual runs, each
    for a DIFFERENT automation/instance (so the per-instance lock never
    conflicts) whose `run_automation` blocks forever (simulating a live
    model call holding its connection). EXACTLY `RUN_CONCURRENCY_LIMIT`
    must start; every one after that must raise `TooManyRunsInFlightError`
    immediately — never reaching `open_held_connection_session`/any DB
    work at all, so a real pool is never exhausted enough to raise a
    `sqlalchemy.exc.TimeoutError` in the first place.

    Removing the `RUN_CONCURRENCY_LIMIT` check (the mutation this test
    guards against) makes ALL 16 start — this assertion goes red.
    """
    total_attempts = RUN_CONCURRENCY_LIMIT + 8
    started_count = 0
    rejected_count = 0
    never_finishes = asyncio.Event()

    async def _blocking_run_automation(*_args, **_kwargs):
        await never_finishes.wait()

    with (
        patch(f"{_MANUAL}.try_acquire_run_lock", AsyncMock(return_value=True)),
        patch(f"{_MANUAL}.release_run_lock", AsyncMock()),
        patch(f"{_MANUAL}.run_automation", side_effect=_blocking_run_automation),
    ):
        for _ in range(total_attempts):
            automation_id = uuid4()
            fake_automation = MagicMock()
            db = AsyncMock()
            db.get = AsyncMock(return_value=fake_automation)
            db.close = AsyncMock()
            factory = MagicMock(return_value=db)
            instance = _fake_instance()

            with patch(f"{_MANUAL}.load_instance_for_blueprint", AsyncMock(return_value=instance)):
                try:
                    started = await manual_run.start_manual_run(
                        automation_id, session_factory=factory
                    )
                except TooManyRunsInFlightError:
                    rejected_count += 1
                    continue
                assert started is True
                started_count += 1

        assert started_count == RUN_CONCURRENCY_LIMIT, (
            f"expected exactly RUN_CONCURRENCY_LIMIT ({RUN_CONCURRENCY_LIMIT}) runs to start, "
            f"got {started_count}"
        )
        assert rejected_count == total_attempts - RUN_CONCURRENCY_LIMIT
        assert len(manual_run._in_flight) == RUN_CONCURRENCY_LIMIT

        never_finishes.set()
        await _drain(manual_run._in_flight)


@pytest.mark.asyncio
async def test_start_manual_run_checks_the_limit_before_any_db_work():
    """The limit check must be the LITERAL first thing `start_manual_run`
    does — proven by never even calling `session_factory` once the
    process is already at capacity."""
    manual_run._in_flight.update(MagicMock() for _ in range(RUN_CONCURRENCY_LIMIT))
    try:
        factory = MagicMock()
        with pytest.raises(TooManyRunsInFlightError):
            await manual_run.start_manual_run(uuid4(), session_factory=factory)
        factory.assert_not_called()
    finally:
        manual_run._in_flight.clear()


@pytest.mark.asyncio
async def test_start_manual_run_succeeds_one_below_the_limit():
    manual_run._in_flight.update(MagicMock() for _ in range(RUN_CONCURRENCY_LIMIT - 1))
    try:
        automation_id = uuid4()
        fake_automation = MagicMock()
        db = AsyncMock()
        db.get = AsyncMock(return_value=fake_automation)
        db.close = AsyncMock()
        factory = MagicMock(return_value=db)
        instance = _fake_instance()

        never_finishes = asyncio.Event()

        async def _blocking_run_automation(*_args, **_kwargs):
            await never_finishes.wait()

        with (
            patch(f"{_MANUAL}.load_instance_for_blueprint", AsyncMock(return_value=instance)),
            patch(f"{_MANUAL}.try_acquire_run_lock", AsyncMock(return_value=True)),
            patch(f"{_MANUAL}.release_run_lock", AsyncMock()),
            patch(f"{_MANUAL}.run_automation", side_effect=_blocking_run_automation),
        ):
            started = await manual_run.start_manual_run(automation_id, session_factory=factory)
            assert started is True
            never_finishes.set()
            real_task = next(t for t in manual_run._in_flight if not isinstance(t, MagicMock))
            await asyncio.gather(real_task, return_exceptions=True)
    finally:
        manual_run._in_flight.clear()


@pytest.mark.asyncio
async def test_start_manual_run_admits_exactly_the_limit_under_true_concurrency():
    """The mutation-proof scenario: fire RUN_CONCURRENCY_LIMIT + 16 (24 in
    total) manual runs via ``asyncio.gather`` — truly
    CONCURRENT arrivals on one event loop, not the sequential `for` loop
    `test_start_manual_run_raises_when_process_is_at_the_limit` above
    drives. `load_instance_for_blueprint` is stubbed to `await
    asyncio.sleep(0)` before returning — a real yield back to the event
    loop, so every other gathered call's own check-and-reserve prefix gets
    a chance to run interleaved with this one's, which is exactly the
    check-then-act race the reservation closes: the four `await`s between the
    RUN_CONCURRENCY_LIMIT check and `_in_flight.add(task)` in
    `start_manual_run` used to let N concurrent callers all observe the
    same stale `len(_in_flight)` in that window.

    Reverting the fix (checking `len(_in_flight)` alone, with no
    synchronous `_pending_reservations` reservation before the first
    `await`) makes this go red: every one of the 24 concurrent calls
    observes `_in_flight` still empty at its check and all 24 start,
    `started_count == 24` and `rejected_count == 0` — not
    `RUN_CONCURRENCY_LIMIT` and `16`.
    """
    total_attempts = RUN_CONCURRENCY_LIMIT + 16
    never_finishes = asyncio.Event()
    results: list[str] = []

    async def _blocking_run_automation(*_args, **_kwargs):
        await never_finishes.wait()

    async def _yielding_load_instance(*_args, **_kwargs):
        # The real yield point: without it, `asyncio.gather` would run
        # each coroutine to completion before starting the next one
        # (nothing else in the un-stubbed path actually suspends for a
        # `session_factory=`-overridden call), and the race this test
        # exists to catch would never have a chance to manifest.
        await asyncio.sleep(0)
        return _fake_instance()

    async def _one_attempt():
        db = AsyncMock()
        db.close = AsyncMock()
        factory = MagicMock(return_value=db)
        try:
            started = await manual_run.start_manual_run(uuid4(), session_factory=factory)
        except TooManyRunsInFlightError:
            results.append("rejected")
        else:
            assert started is True
            results.append("started")

    with (
        patch(
            f"{_MANUAL}.load_instance_for_blueprint", AsyncMock(side_effect=_yielding_load_instance)
        ),
        patch(f"{_MANUAL}.try_acquire_run_lock", AsyncMock(return_value=True)),
        patch(f"{_MANUAL}.release_run_lock", AsyncMock()),
        patch(f"{_MANUAL}.run_automation", side_effect=_blocking_run_automation),
    ):
        await asyncio.gather(*(_one_attempt() for _ in range(total_attempts)))

        started_count = results.count("started")
        rejected_count = results.count("rejected")

        assert started_count == RUN_CONCURRENCY_LIMIT, (
            f"expected exactly RUN_CONCURRENCY_LIMIT ({RUN_CONCURRENCY_LIMIT}) of "
            f"{total_attempts} truly concurrent calls to start, got {started_count} "
            f"(this is the check-then-act race the reservation closes — a stale `len(_in_flight)` "
            f"read lets every concurrent caller through)"
        )
        assert rejected_count == total_attempts - RUN_CONCURRENCY_LIMIT
        assert len(manual_run._in_flight) == RUN_CONCURRENCY_LIMIT
        assert manual_run._pending_reservations == 0

        never_finishes.set()
        await _drain(manual_run._in_flight)


@pytest.mark.asyncio
async def test_start_manual_run_releases_reservation_when_it_fails_after_reserving():
    """A start that fails AFTER reserving its slot (`_pending_reservations`) — here,
    because the automation has no `automation_instances` row at all
    (`InternalStateError`) — must release the reservation,
    not leak it.

    Mutation proof: move the `_pending_reservations -= 1` release out of
    the `finally` (e.g. decrementing only on the success `return True`
    path) and this test goes red — after RUN_CONCURRENCY_LIMIT
    failed-after-reservation attempts, the reservation counter never
    drains, and the follow-up call below (which should succeed) instead
    incorrectly raises `TooManyRunsInFlightError`.
    """
    with patch(f"{_MANUAL}.load_instance_for_blueprint", AsyncMock(return_value=None)):
        for _ in range(RUN_CONCURRENCY_LIMIT):
            db = AsyncMock()
            db.close = AsyncMock()
            factory = MagicMock(return_value=db)
            with pytest.raises(InternalStateError):
                await manual_run.start_manual_run(uuid4(), session_factory=factory)

    # No leak: both the reservation counter and the (untouched, in this
    # path) in-flight set are back to empty after every attempt failed.
    assert manual_run._pending_reservations == 0
    assert manual_run._in_flight == set()

    # Proof by consequence: a follow-up call must still be able to start
    # RUN_CONCURRENCY_LIMIT runs — it would incorrectly get
    # TooManyRunsInFlightError if any of the failed attempts above had
    # leaked its reservation.
    automation_id = uuid4()
    db = AsyncMock()
    db.close = AsyncMock()
    factory = MagicMock(return_value=db)
    instance = _fake_instance()
    never_finishes = asyncio.Event()

    async def _blocking_run_automation(*_args, **_kwargs):
        await never_finishes.wait()

    with (
        patch(f"{_MANUAL}.load_instance_for_blueprint", AsyncMock(return_value=instance)),
        patch(f"{_MANUAL}.try_acquire_run_lock", AsyncMock(return_value=True)),
        patch(f"{_MANUAL}.release_run_lock", AsyncMock()),
        patch(f"{_MANUAL}.run_automation", side_effect=_blocking_run_automation),
    ):
        started = await manual_run.start_manual_run(automation_id, session_factory=factory)
        assert started is True
        never_finishes.set()
        await _drain(manual_run._in_flight)
