"""A spread's next window through the REAL scheduler call site: ``_claim_and_run_batch`` claims a
due step, the run ends later than its
fire time, and the recompute must land in the right window — never skipping one,
never running the same occurrence twice."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlalchemy import select

from backend.automations.scheduler import _claim_and_run_batch
from backend.db.constants import AutomationBlockKind, StepRole
from backend.db.models.automations import AutomationInstance, AutomationInstanceStep, AutomationStep
from backend.tests.integration.test_automation_engine_swap import (
    _fetch_trigger_step,
    _get_seeded_block,
    _make_graph_automation,
    _make_user_committed,
    seeded_blocks,  # noqa: F401  (module fixtures: seeded blocks, the session factory)
    session_factory,  # noqa: F401
)

pytestmark = pytest.mark.default_own_automation_persona


class _ZeroRng(random.Random):
    """Every offset is 0, so a stored next_run_at is its window's START."""

    def randint(self, a, b):  # type: ignore[override]
        return a


def _at(day: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 1, day, hh, mm, ss, tzinfo=UTC)


async def _scenario(maker, params: dict, *, due_at: datetime, run_ends: datetime) -> datetime:
    """One due run, claimed for real; the run 'ends' at *run_ends*. Returns the
    trigger step's stored next_run_at."""
    chat = await _get_seeded_block(maker, AutomationBlockKind.DELIVERY, "chat")
    user = await _make_user_committed(maker)
    automation = await _make_graph_automation(maker, user.id, delivery_block=chat)
    async with maker() as session:
        step = (
            await session.execute(
                select(AutomationStep).where(
                    AutomationStep.automation_id == automation.id,
                    AutomationStep.role == StepRole.TRIGGER,
                )
            )
        ).scalar_one()
        step.params = params
        inst = (
            await session.execute(
                select(AutomationInstance).where(AutomationInstance.blueprint_id == automation.id)
            )
        ).scalar_one()
        inst_step = (
            await session.execute(
                select(AutomationInstanceStep).where(
                    AutomationInstanceStep.instance_id == inst.id,
                    AutomationInstanceStep.step_id == step.id,
                )
            )
        ).scalar_one()
        inst_step.params = params
        inst_step.next_run_at = due_at
        await session.commit()

    async def fake_run(db, automation, instance, **kwargs):
        instance.last_run_at = run_ends
        await db.commit()

    with (
        patch("backend.automations.scheduler.run_automation", fake_run),
        patch("backend.schemas.cron_schedule._SYSTEM_RANDOM", _ZeroRng(0)),
    ):
        await _claim_and_run_batch(db_factory=maker)
    return (await _fetch_trigger_step(maker, automation.id)).next_run_at


@pytest.mark.asyncio
async def test_a_run_that_ends_after_the_next_occurrence_skips_no_window(session_factory):  # noqa: F811
    # hourly + 50 min; fired 09:50, took 15 min: ended 10:05, after 10:00's occurrence
    params = {"cron": "0 * * * *", "jitter_seconds": 3000}
    nxt = await _scenario(session_factory, params, due_at=_at(5, 9, 50), run_ends=_at(5, 10, 5))
    assert nxt == _at(5, 10, 0)  # 10:00's window, not 11:00's


@pytest.mark.asyncio
async def test_a_run_fired_early_in_its_window_does_not_run_the_same_occurrence_twice(
    session_factory,  # noqa: F811
):
    # daily 09:00 + 2 h, offset 0: fired 09:00, ended 09:01
    params = {"cron": "0 9 * * *", "jitter_seconds": 7200}
    nxt = await _scenario(session_factory, params, due_at=_at(5, 9, 0), run_ends=_at(5, 9, 1))
    assert nxt == _at(6, 9, 0)  # tomorrow's window, not today's 09:00 again


@pytest.mark.asyncio
async def test_the_largest_spread_with_scheduler_lag_skips_no_window(session_factory):  # noqa: F811
    # hourly + 3540 (the most the gap rule allows): fired in the window's last minute
    # (09:59:00), the tick lagged 30 s, the run took 0 s
    params = {"cron": "0 * * * *", "jitter_seconds": 3540}
    nxt = await _scenario(
        session_factory, params, due_at=_at(5, 9, 59, 0), run_ends=_at(5, 9, 59, 30)
    )
    assert nxt == _at(5, 10, 0)


@pytest.mark.asyncio
async def test_without_a_spread_the_recompute_is_unchanged(session_factory):  # noqa: F811
    nxt = await _scenario(
        session_factory,
        {"cron": "0 * * * *"},
        due_at=_at(5, 9, 0),
        run_ends=_at(5, 9, 15),
    )
    assert nxt == _at(5, 10, 0)
