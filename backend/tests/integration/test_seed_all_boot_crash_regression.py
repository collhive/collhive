"""Regression test — the exact reported boot crash.

`make dev` on master crashed at boot: `seed_automation_blocks()` looked up
"any trigger block with subtype scheduled" via `.scalar_one_or_none()`. An
admin (or an e2e run) can create a second
`trigger/scheduled` block through the admin UI; once a second row of that
(kind, subtype) exists, `.scalar_one_or_none()` raises
`sqlalchemy.exc.MultipleResultsFound` and the backend never finishes
`seed_all()` — every subsequent boot fails.

Kept in its own file/module (rather than folded into the parametrized
`test_seed_automation_blocks.py`) so its `_clean_slate` truncation — which
runs once per test module, not per test function — never shares
`trigger/scheduled` rows with that file's own `trigger/scheduled`
parametrize case.

This is the RED -> GREEN proof: reverting only the fix in
`backend/db/seed.py` (i.e. going back to `.scalar_one_or_none()` matched on
`(kind, subtype)` alone, with no `display_name` predicate and no
`.scalars().first()`/`ORDER BY`) makes the test below fail on its second
`seed_all()` call with `sqlalchemy.exc.MultipleResultsFound: Multiple rows
were found when one or none was required` — verified by hand while
preparing this fix.
With the fix in place, it passes.

Requires PostgreSQL (TEST_DATABASE_URL).
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    AutomationBlockSubtype,
)
from backend.db.models.automations import AutomationBlock
from backend.db.models.tenant import TenantConfig

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture
def session_factory():
    engine = create_async_engine(ASYNC_URL)
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://collhive.test")
    for var in ("BOOTSTRAP_ADMIN_EMAIL", "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_AUDIENCE"):
        monkeypatch.delenv(var, raising=False)


async def _insert_admin_trigger_block(
    session_factory, *, display_name: str, created_at: datetime
) -> uuid.UUID:
    async with session_factory() as session:
        block = AutomationBlock(
            kind=AutomationBlockKind.TRIGGER,
            subtype=AutomationBlockSubtype.SCHEDULED,
            display_name=display_name,
            description="Admin-authored scheduled trigger — must never be touched by the seed.",
            config={},
            parameter_schema={"type": "object", "properties": {}},
            max_autonomy=None,
            caps={},
            enabled=True,
        )
        session.add(block)
        await session.flush()
        block_id = block.id
        await session.execute(
            sa.update(AutomationBlock)
            .where(AutomationBlock.id == block_id)
            .values(created_at=created_at, updated_at=created_at)
        )
        await session.commit()
    return block_id


async def _ensure_tenant_config(session_factory) -> None:
    async with session_factory() as session:
        existing = (await session.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
        if existing is None:
            session.add(
                TenantConfig(
                    tenant_name="Test",
                    app_display_name="Test",
                    public_url="https://collhive.test",
                )
            )
            await session.commit()


@pytest.mark.asyncio
async def test_seed_all_survives_second_admin_created_scheduled_trigger_block(session_factory):
    """Reproduces the exact boot-crash report end-to-end via `seed_all()`."""
    from backend.db.seed import seed_all

    await _ensure_tenant_config(session_factory)

    now = datetime.now(UTC)

    # An admin-created scheduled-trigger block present before the very first
    # boot ever seeds anything.
    admin_block_1 = await _insert_admin_trigger_block(
        session_factory, display_name="Nightly Sync", created_at=now - timedelta(days=2)
    )

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_all()  # first boot: creates the seed's own "Scheduled Trigger" row

    # A second admin/e2e-created scheduled-trigger block — exactly what
    # happened on a dev database (an e2e-created block).
    admin_block_2 = await _insert_admin_trigger_block(
        session_factory, display_name="e2e-Scheduled Check", created_at=now + timedelta(days=2)
    )

    # This is the crashing boot — must succeed, not raise
    # MultipleResultsFound.
    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_all()

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                AutomationBlock.subtype == AutomationBlockSubtype.SCHEDULED,
            )
        )
        all_trigger_blocks = result.scalars().all()

    names = sorted(b.display_name for b in all_trigger_blocks)
    assert names == ["Nightly Sync", "Scheduled Trigger", "e2e-Scheduled Check"], (
        f"Expected the two admin blocks plus exactly one seeded 'Scheduled "
        f"Trigger' row, got: {names}"
    )

    # Both admin rows are exactly as created — untouched by the seed.
    async with session_factory() as session:
        b1 = (
            await session.execute(
                select(AutomationBlock).where(AutomationBlock.id == admin_block_1)
            )
        ).scalar_one()
        b2 = (
            await session.execute(
                select(AutomationBlock).where(AutomationBlock.id == admin_block_2)
            )
        ).scalar_one()

    assert b1.display_name == "Nightly Sync"
    assert b1.updated_at == now - timedelta(days=2)
    assert b2.display_name == "e2e-Scheduled Check"
    assert b2.updated_at == now + timedelta(days=2)
