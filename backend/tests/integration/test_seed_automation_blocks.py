"""Integration tests for `backend.db.seed`.

`seed_automation_blocks()` used to look up "any block of this
(kind, subtype)" with `.scalar_one_or_none()` — safe only while its own row
is the sole block of that (kind, subtype). Admins can author further blocks
of the same (kind, subtype) through the admin UI (a second scheduled-trigger
block, a second chat-delivery block, ...), and once a second row exists,
`.scalar_one_or_none()` raises `sqlalchemy.exc.MultipleResultsFound`,
crashing every subsequent boot (the exact production scenario: an
e2e-created second `trigger/scheduled` block on a dev database).

Covers, per audited (kind, subtype, display_name) triple (all 5 lookups in
`seed_automation_blocks`):

  1. `test_seed_automation_blocks_survives_extra_admin_blocks_of_same_kind_subtype`
     (parametrized over the 5 triples): with an admin-created block of the
     same (kind, subtype) but a DIFFERENT display_name already present
     (OLDER than the seed's own row), then a second admin-created block of
     the same (kind, subtype) added AFTER the seed's own row exists (NEWER),
     `seed_all()` run twice:
       - never raises (this is the boot-crash regression — see the module
         docstring above: before the fix, the SECOND `seed_all()` call in
         this exact scenario raises `MultipleResultsFound`, because by then
         there are two non-seed rows of the same (kind, subtype) and the old
         lookup matched on (kind, subtype) alone)
       - creates exactly ONE row matching (kind, subtype, display_name) —
         the seed's own canonical row — even though it is neither the
         oldest nor the newest row of that (kind, subtype)
       - never modifies either admin-created row (same id, display_name,
         description, config, updated_at before and after)

  2. `test_seed_automation_blocks_survives_coincidental_own_display_name_duplicate`
     (parametrized over the same 5 triples): TWO
     pre-existing rows already carry the seed's OWN (kind, subtype,
     display_name) triple — `display_name` can't disambiguate them, so this
     exercises the `.scalars().first()` half of the fix specifically (the
     coincidental-name edge case the `seed_automation_blocks` docstring
     names). `seed_all()` run twice must not raise and must not insert a
     third row.

The exact end-to-end reproduction of the reported crash (a second
admin-created `trigger/scheduled` block) is `test_seed_all_boot_crash_regression.py`
— kept in its own file/module so its own `_clean_slate` truncation isn't
sharing state with this file's parametrized rows for the same (kind, subtype).

`seed_tenant_config`/`seed_system_config`'s own `scalar_one_or_none()`
calls were also audited for it (see `backend/db/seed.py`'s module-level
comment) and found not to need this fix: both use
`.limit(1)` against a table that is a true singleton (`system_config` has
`CHECK (id = 1)`; `tenant_config` has no other insert path anywhere in the
app) so they can never observe more than one row. (`seed_roles` went with
the roles table.)

Requires PostgreSQL (TEST_DATABASE_URL).
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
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

# The exact (kind, subtype, display_name) triples `seed_automation_blocks()`
# writes — one per lookup this fix touched.
_SEEDED_TRIPLES = [
    (AutomationBlockKind.TRIGGER, AutomationBlockSubtype.SCHEDULED, "Scheduled Trigger"),
    (AutomationBlockKind.ACTION, AutomationBlockSubtype.AI_STEP, "Daily Digest"),
    (AutomationBlockKind.DELIVERY, AutomationBlockSubtype.CHAT, "Chat Delivery"),
    (AutomationBlockKind.CONDITION, AutomationBlockSubtype.EXPRESSION, "If / Else"),
    (AutomationBlockKind.FOR_EACH, AutomationBlockSubtype.FOR_EACH, "For Each"),
]


@pytest.fixture
def session_factory():
    engine = create_async_engine(ASYNC_URL)
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """Seed_tenant_config's first-boot branch needs PUBLIC_URL; seed_bootstrap_admin
    must stay a no-op (BOOTSTRAP_ADMIN_EMAIL unset)."""
    monkeypatch.setenv("PUBLIC_URL", "https://collhive.test")
    for var in ("BOOTSTRAP_ADMIN_EMAIL", "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_AUDIENCE"):
        monkeypatch.delenv(var, raising=False)


@pytest_asyncio.fixture(autouse=True)
async def _reset_automation_blocks(session_factory):
    """Function-scoped, unlike this module's `_clean_slate` (conftest.py,
    scope="module" — truncates once per FILE). Both test functions below
    reuse the same 5 (kind, subtype, display_name) triples, so without this
    a later parametrize case (or the second test function) would see rows
    a PRIOR case left behind and misread them as pre-existing state it
    never created itself."""
    async with session_factory() as session:
        await session.execute(sa.delete(AutomationBlock))
        await session.commit()
    yield


async def _insert_admin_block(
    session_factory,
    *,
    kind: str,
    subtype: str,
    display_name: str,
    created_at: datetime,
) -> uuid.UUID:
    """Commit an admin-authored block of the given (kind, subtype) — mirrors
    exactly what an admin creates through the admin UI/API, distinct from
    anything the seed itself writes (different display_name)."""
    async with session_factory() as session:
        block = AutomationBlock(
            kind=kind,
            subtype=subtype,
            display_name=display_name,
            description="Admin-authored block — must never be touched by the seed.",
            config={},
            parameter_schema={"type": "object", "properties": {}},
            max_autonomy=None,
            caps={},
            enabled=True,
        )
        session.add(block)
        await session.flush()
        block_id = block.id
        # Force created_at/updated_at so we control ordering relative to the
        # seed's own row (server_default would otherwise always be "now").
        await session.execute(
            sa.update(AutomationBlock)
            .where(AutomationBlock.id == block_id)
            .values(created_at=created_at, updated_at=created_at)
        )
        await session.commit()
    return block_id


async def _get_block(session_factory, block_id: uuid.UUID) -> AutomationBlock:
    async with session_factory() as session:
        result = await session.execute(
            select(AutomationBlock).where(AutomationBlock.id == block_id)
        )
        return result.scalar_one()


async def _ensure_tenant_config(session_factory) -> None:
    """seed_all() -> seed_tenant_config() takes the "existing row" branch
    cleanly regardless of PUBLIC_URL quirks; pre-seeding here keeps this
    file's assertions scoped to automation_blocks."""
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


# ---------------------------------------------------------------------------
# Test 1 — every audited lookup, parametrized: extra admin blocks (older AND
# newer than the seed's own row) never crash the seed and are never touched.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,subtype,display_name", _SEEDED_TRIPLES)
async def test_seed_automation_blocks_survives_extra_admin_blocks_of_same_kind_subtype(
    session_factory, kind, subtype, display_name
):
    from backend.db.seed import seed_all

    await _ensure_tenant_config(session_factory)

    now = datetime.now(UTC)

    # An admin-created block of the SAME (kind, subtype) already exists,
    # OLDER than the seed's own row is about to be.
    older_admin_id = await _insert_admin_block(
        session_factory,
        kind=kind,
        subtype=subtype,
        display_name=f"Admin Older {kind}/{subtype}",
        created_at=now - timedelta(days=1),
    )

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_all()  # first boot: must create the seed's own canonical row

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == kind,
                AutomationBlock.subtype == subtype,
                AutomationBlock.display_name == display_name,
            )
        )
        rows = result.scalars().all()
    assert len(rows) == 1, (
        f"Expected exactly one seeded {kind}/{subtype} row named {display_name!r} "
        f"after the first seed_all() call, found {len(rows)}"
    )
    seed_row_id = rows[0].id

    # A SECOND admin-created block of the same (kind, subtype), NEWER than
    # the seed's own row — this is the exact shape of the reported crash:
    # two non-seed rows of the same (kind, subtype) once the seed's own row
    # is counted too.
    newer_admin_id = await _insert_admin_block(
        session_factory,
        kind=kind,
        subtype=subtype,
        display_name=f"Admin Newer {kind}/{subtype}",
        created_at=now + timedelta(days=1),
    )

    # Re-running seed_all() (i.e. a second boot) must NOT raise
    # MultipleResultsFound — this is the boot-crash regression.
    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_all()
        await seed_all()  # a third time, for good measure — still idempotent

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == kind,
                AutomationBlock.subtype == subtype,
                AutomationBlock.display_name == display_name,
            )
        )
        rows = result.scalars().all()
    assert len(rows) == 1, (
        f"Expected exactly one seeded {kind}/{subtype} row named {display_name!r} "
        f"after repeated seed_all() calls with extra admin blocks present, found "
        f"{len(rows)}"
    )
    assert rows[0].id == seed_row_id, "seed_all() must not create a second seed row"

    # Neither admin-created row was touched (not updated, not deleted).
    older_admin = await _get_block(session_factory, older_admin_id)
    assert older_admin.display_name == f"Admin Older {kind}/{subtype}"
    assert older_admin.description == "Admin-authored block — must never be touched by the seed."
    assert older_admin.updated_at == now - timedelta(days=1)

    newer_admin = await _get_block(session_factory, newer_admin_id)
    assert newer_admin.display_name == f"Admin Newer {kind}/{subtype}"
    assert newer_admin.description == "Admin-authored block — must never be touched by the seed."
    assert newer_admin.updated_at == now + timedelta(days=1)


# ---------------------------------------------------------------------------
# Test 2 — the `.scalars().first()` half of the fix:
# two PRE-EXISTING rows already carry the seed's OWN (kind, subtype,
# display_name) triple. `display_name` alone can't disambiguate them; only
# `.scalars().first()` (over `.scalar_one_or_none()`) keeps this from
# raising.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,subtype,display_name", _SEEDED_TRIPLES)
async def test_seed_automation_blocks_survives_coincidental_own_display_name_duplicate(
    session_factory, kind, subtype, display_name
):
    """Two rows already carry the seed's own exact (kind, subtype,
    display_name) triple — reachable in the product: the Blocks UI lets an
    admin name a new block anything, including a name that collides with a
    seeded one. Adding `display_name` to the lookup's WHERE clause does not
    help here, since both rows satisfy it; only `.scalars().first()` over
    the deterministic `ORDER BY created_at, id` (instead of
    `scalar_one_or_none()`) keeps `seed_all()` from raising
    `MultipleResultsFound` in this shape.

    `seed_all()` must not raise, and must not insert a third row — it picks
    one of the two existing rows as "the seed's own" and treats the seed as
    already done. Neither pre-existing row is deleted.
    """
    from backend.db.seed import seed_all

    await _ensure_tenant_config(session_factory)

    now = datetime.now(UTC)

    first_id = await _insert_admin_block(
        session_factory,
        kind=kind,
        subtype=subtype,
        display_name=display_name,
        created_at=now - timedelta(days=1),
    )
    second_id = await _insert_admin_block(
        session_factory,
        kind=kind,
        subtype=subtype,
        display_name=display_name,
        created_at=now + timedelta(days=1),
    )

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_all()
        await seed_all()  # a second boot — still idempotent

    async with session_factory() as session:
        result = await session.execute(
            select(AutomationBlock).where(
                AutomationBlock.kind == kind,
                AutomationBlock.subtype == subtype,
                AutomationBlock.display_name == display_name,
            )
        )
        rows = result.scalars().all()

    assert len(rows) == 2, (
        f"Expected the seed to treat one of the two pre-existing {kind}/{subtype} "
        f"rows named {display_name!r} as its own and insert nothing further, "
        f"found {len(rows)} row(s)"
    )
    assert {r.id for r in rows} == {first_id, second_id}, (
        "seed_all() must not create a third row, and must not delete either pre-existing row"
    )


@pytest.mark.asyncio
async def test_seed_backfills_cron_schema_onto_a_scheduled_trigger_seeded_before_cron_support(
    session_factory,
):
    """The seeder skips an existing block, so an install seeded
    with the old ``daily_at`` schema gets ``cron``/``timezone`` by backfill —
    once; an admin block that never declared ``daily_at`` is untouched."""
    from backend.db.seed import seed_automation_blocks

    legacy_schema = {
        "type": "object",
        "properties": {
            "daily_at": {"type": "string", "pattern": "^\\d{2}:\\d{2}$"},
            "interval_seconds": {"type": "integer", "minimum": 60},
        },
    }
    async with session_factory() as session:
        legacy = AutomationBlock(
            kind=AutomationBlockKind.TRIGGER,
            subtype=AutomationBlockSubtype.SCHEDULED,
            display_name="Scheduled Trigger",
            description="Runs the automation on a fixed schedule. Provide either daily_at.",
            config={},
            parameter_schema=legacy_schema,
            caps={},
            enabled=True,
        )
        other = AutomationBlock(
            kind=AutomationBlockKind.TRIGGER,
            subtype=AutomationBlockSubtype.SCHEDULED,
            display_name="Admin scheduled",
            description="Mine.",
            config={},
            parameter_schema={"type": "object", "properties": {}},
            caps={},
            enabled=True,
        )
        session.add_all([legacy, other])
        await session.commit()
        legacy_id, other_id = legacy.id, other.id

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_automation_blocks()
        await seed_automation_blocks()  # idempotent

    async with session_factory() as session:
        legacy = await session.get(AutomationBlock, legacy_id)
        other = await session.get(AutomationBlock, other_id)
    props = legacy.parameter_schema["properties"]
    assert set(props) == {"cron", "timezone", "interval_seconds", "jitter_seconds"}
    assert "daily_at" not in legacy.description and "cron" in legacy.description
    assert other.parameter_schema == {"type": "object", "properties": {}}
    assert other.description == "Mine."


@pytest.mark.asyncio
async def test_a_freshly_seeded_scheduled_trigger_declares_cron_timezone_and_interval(
    session_factory,
):
    from backend.db.seed import seed_automation_blocks

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_automation_blocks()
    async with session_factory() as session:
        block = (
            await session.execute(
                select(AutomationBlock).where(
                    AutomationBlock.subtype == AutomationBlockSubtype.SCHEDULED,
                    AutomationBlock.display_name == "Scheduled Trigger",
                )
            )
        ).scalar_one()
    assert set(block.parameter_schema["properties"]) == {
        "cron",
        "timezone",
        "interval_seconds",
        "jitter_seconds",
    }
    assert "cron" in block.description and "daily_at" not in block.description


@pytest.mark.asyncio
async def test_seed_backfills_jitter_seconds_onto_a_block_seeded_after_cron_support(
    session_factory,
):
    """A scheduled trigger that already has ``cron`` but not
    ``jitter_seconds`` gets exactly that key (an undeclared key is a 400 on
    enable / PATCH / graph save); an admin block without ``cron`` is untouched."""
    from backend.db.seed import seed_automation_blocks

    cron_schema = {
        "type": "object",
        "properties": {
            "cron": {"type": "string"},
            "timezone": {"type": "string"},
            "interval_seconds": {"type": "integer", "minimum": 60},
        },
    }
    async with session_factory() as session:
        post_cron = AutomationBlock(
            kind=AutomationBlockKind.TRIGGER,
            subtype=AutomationBlockSubtype.SCHEDULED,
            display_name="Scheduled Trigger",
            description="Runs the automation on a cron schedule.",
            config={},
            parameter_schema=cron_schema,
            caps={},
            enabled=True,
        )
        other = AutomationBlock(
            kind=AutomationBlockKind.TRIGGER,
            subtype=AutomationBlockSubtype.SCHEDULED,
            display_name="Admin scheduled",
            description="Mine.",
            config={},
            parameter_schema={"type": "object", "properties": {}},
            caps={},
            enabled=True,
        )
        session.add_all([post_cron, other])
        await session.commit()
        post_id, other_id = post_cron.id, other.id

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_automation_blocks()
        await seed_automation_blocks()  # idempotent

    async with session_factory() as session:
        post_cron = await session.get(AutomationBlock, post_id)
        other = await session.get(AutomationBlock, other_id)
    props = post_cron.parameter_schema["properties"]
    assert set(props) == {"cron", "timezone", "interval_seconds", "jitter_seconds"}
    assert props["jitter_seconds"]["maximum"] == 43200
    assert post_cron.description == "Runs the automation on a cron schedule."
    assert other.parameter_schema == {"type": "object", "properties": {}}


@pytest.mark.asyncio
async def test_seed_backfill_leaves_an_admin_edited_schema_without_the_key_absent(session_factory):
    """An admin who removed ``jitter_seconds`` (to forbid spreads) or
    added their own property keeps exactly that schema across every boot."""
    from backend.db.seed import seed_automation_blocks

    removed = {
        "type": "object",
        "properties": {"cron": {"type": "string"}, "timezone": {"type": "string"}},
    }
    extended = {
        "type": "object",
        "properties": {
            "cron": {"type": "string"},
            "timezone": {"type": "string"},
            "interval_seconds": {"type": "integer"},
            "team": {"type": "string"},
        },
    }
    ids = []
    async with session_factory() as session:
        for name, schema in (("Admin no spread", removed), ("Admin extended", extended)):
            block = AutomationBlock(
                kind=AutomationBlockKind.TRIGGER,
                subtype=AutomationBlockSubtype.SCHEDULED,
                display_name=name,
                description="Mine.",
                config={},
                parameter_schema=schema,
                caps={},
                enabled=True,
            )
            session.add(block)
            await session.flush()
            ids.append(block.id)
        await session.commit()

    with patch("backend.db.seed.AsyncSessionLocal", session_factory):
        await seed_automation_blocks()
        await seed_automation_blocks()

    async with session_factory() as session:
        blocks = [await session.get(AutomationBlock, i) for i in ids]
    assert blocks[0].parameter_schema == removed
    assert blocks[1].parameter_schema == extended
    assert all("jitter_seconds" not in b.parameter_schema["properties"] for b in blocks)
