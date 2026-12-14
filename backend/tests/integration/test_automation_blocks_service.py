"""Integration tests for the automation-blocks SERVICE layer.

Proves the extraction in ``backend/services/automation_blocks.py`` is
directly callable and HTTP-agnostic — this is what the Admin Control MCP
tools will call instead of going through the REST layer:

  1. list_automation_blocks() returns all blocks (enabled + disabled),
     ordered by (kind, display_name).
  2. get_automation_block() returns the correct block for a known id.
  3. get_automation_block() with an unknown id raises NotFoundError (a
     plain domain exception) — NOT fastapi.HTTPException.

The WRITE side (create/update/delete_automation_block):

  4. create_automation_block() persists the row AND writes an
     audit_admin_actions row (AUTOMATION_BLOCK_CREATED, actor = the passed
     admin) — proving the audit write now lives IN the service, not the
     REST handler.
  5. create_automation_block() with a dangling required_skill_id raises
     ValidationError(status_code=400) — a plain domain exception.
  6. update_automation_block() persists changes AND writes an
     AUTOMATION_BLOCK_UPDATED audit row.
  7. update_automation_block() with an unknown id raises NotFoundError.
  8. update_automation_block() with an invalid EFFECTIVE (kind, subtype)
     pair raises ValidationError(status_code=422).
  9. delete_automation_block() referenced by a step raises ConflictError
     (NOT HTTPException) and writes no audit row / deletes nothing.
  10. delete_automation_block() writes an AUTOMATION_BLOCK_DELETED audit row.

The existing HTTP-level tests in test_admin_automation_blocks.py stay
green, unmodified, proving the REST handlers still produce identical
responses now that they're thin wrappers over this service layer.

Audit-row tests use a COMMITTED session (``session_factory``), not the
per-test rolled-back ``db`` fixture — ``write_admin_action`` is
fire-and-forget (``asyncio.create_task``) and opens its own DB session, so
the actor/block it references via FK must already be committed and visible
to that other session. Mirrors ``test_telemetry.py``'s
``asyncio.all_tasks()`` diffing pattern to await the background insert
before asserting on it, and ``test_admin_automation_blocks.py``'s
committed-user pattern for the same reason.
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.constants import AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AutomationBlockKind,
)
from backend.db.models.automations import Automation, AutomationBlock, AutomationStep
from backend.db.models.governance import AdminAction
from backend.db.models.identity import User
from backend.schemas.automations import BlockCreate, BlockUpdate
from backend.services.automation_blocks import (
    create_automation_block,
    delete_automation_block,
    get_automation_block,
    list_automation_blocks,
    update_automation_block,
)
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.tests.integration.conftest import _current_test_session

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


# ---------------------------------------------------------------------------
# Session factory for committed reads/writes (audit-row tests)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    """Yield a fresh-engine sessionmaker for committed reads/writes."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_committed_admin_user(session_factory: async_sessionmaker) -> User:
    """Create an admin User in a committed session (visible to other sessions)."""
    uid = uuid.uuid4()
    async with session_factory() as s:
        await s.flush()
        user = User(
            email=f"committed-admin-{uid}@test.local",
            display_name="Committed Admin",
            sso_subject=f"sub-committed-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_admin_user(db: AsyncSession) -> User:
    """Create and flush an admin User within the test transaction."""
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_block(
    db: AsyncSession,
    *,
    kind: str = AutomationBlockKind.ACTION,
    subtype: str = "ai_step",
    display_name: str | None = None,
    enabled: bool = True,
    max_autonomy: str | None = "read_only",
) -> AutomationBlock:
    """Create and flush an AutomationBlock within the test transaction."""
    block = AutomationBlock(
        kind=kind,
        subtype=subtype,
        display_name=display_name or f"block-{uuid.uuid4()}",
        enabled=enabled,
        max_autonomy=max_autonomy,
    )
    db.add(block)
    await db.flush()
    return block


# ---------------------------------------------------------------------------
# Test 1: list_automation_blocks() returns all blocks, ordered
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_automation_blocks_returns_enabled_and_disabled(db):
    admin = await _make_admin_user(db)
    enabled_block = await _make_block(db, display_name="Enabled", enabled=True)
    disabled_block = await _make_block(db, display_name="Disabled", enabled=False)

    results = await list_automation_blocks(admin)

    ids_returned = {r.id for r in results}
    assert enabled_block.id in ids_returned
    assert disabled_block.id in ids_returned


# ---------------------------------------------------------------------------
# Test 2: get_automation_block() returns the correct block
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_automation_block_returns_correct_block(db):
    admin = await _make_admin_user(db)
    block = await _make_block(
        db,
        display_name="Fetch Me",
        kind=AutomationBlockKind.DELIVERY,
        subtype="chat",
    )

    result = await get_automation_block(admin, block.id)

    assert result.id == block.id
    assert result.display_name == "Fetch Me"
    assert result.subtype == "chat"


# ---------------------------------------------------------------------------
# Test 3: get_automation_block() with unknown id raises NotFoundError,
# NOT fastapi.HTTPException — proves the service layer is HTTP-agnostic
# and directly callable (what the MCP tool will do).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_automation_block_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)

    with pytest.raises(NotFoundError):
        await get_automation_block(admin, uuid.uuid4())


# ---------------------------------------------------------------------------
# create_automation_block()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_automation_block_persists_row_and_writes_audit_action(session_factory):
    """create_automation_block() commits the block AND writes an
    AUTOMATION_BLOCK_CREATED audit_admin_actions row with the passed actor —
    proving the audit write moved INTO the service."""
    admin = await _make_committed_admin_user(session_factory)
    body = BlockCreate(
        kind="action",
        subtype="ai_step",
        display_name="Service Created Block",
        max_autonomy="read_only",
        source="free_prompt",
    )

    before = asyncio.all_tasks()
    result = await create_automation_block(admin, body)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.display_name == "Service Created Block"
    assert result.kind == "action"

    async with session_factory() as s:
        persisted = await s.get(AutomationBlock, result.id)
        assert persisted is not None
        assert persisted.display_name == "Service Created Block"

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_CREATED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected an AUTOMATION_BLOCK_CREATED audit row"
        assert audit_row.confirmed_payload["block_id"] == str(result.id)
        assert audit_row.confirmed_payload["display_name"] == "Service Created Block"
        assert audit_row.tables_written == ["automation_blocks"]


@pytest.mark.asyncio
async def test_create_automation_block_bad_required_skill_raises_validation_error(db):
    """A dangling required_skill_id raises ValidationError(status_code=400) —
    a plain domain exception, NOT fastapi.HTTPException — mirroring the
    pre-refactor REST handler's 400."""
    admin = await _make_admin_user(db)
    bad_skill_id = uuid.uuid4()
    body = BlockCreate(
        kind="action",
        subtype="ai_step",
        display_name="Bad Skill Block",
        required_skill_id=bad_skill_id,
        source="free_prompt",
    )

    with pytest.raises(ValidationError) as exc_info:
        await create_automation_block(admin, body)

    assert exc_info.value.status_code == 400
    assert str(bad_skill_id) in str(exc_info.value)


async def _personal_skill(db) -> uuid.UUID:
    """A PERSONAL skill of a fresh user on a fresh persona."""
    from backend.tests.fixtures.persona_access import (
        ensure_model_id,
        make_persona,
        make_personal_skill,
    )

    owner = User(
        email=f"owner-{uuid.uuid4()}@test.local",
        display_name="Owner",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(owner)
    await db.flush()
    persona = await make_persona(db, model_id=await ensure_model_id(db))
    return (await make_personal_skill(db, owner.id, persona.id)).id


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["required_skill_id", "source_skill_id"])
async def test_admin_block_can_never_pin_a_personal_skill(db, field):
    """A personal skill reads as unknown on
    create and on update of an admin block — 400 "does not reference a known
    skill", for both the visibility gate and the pinned skill."""
    admin = await _make_admin_user(db)
    skill_id = await _personal_skill(db)
    extra = (
        {"source": "free_prompt"} if field == "required_skill_id" else {"source": "library_skill"}
    )
    with pytest.raises(ValidationError) as exc_info:
        await create_automation_block(
            admin,
            BlockCreate(
                kind="action",
                subtype="ai_step",
                display_name="Pins personal",
                **{field: skill_id},
                **extra,
            ),
        )
    assert exc_info.value.status_code == 400
    assert "does not reference a known skill" in str(exc_info.value)

    block = AutomationBlock(
        kind=AutomationBlockKind.ACTION,
        subtype="ai_step",
        display_name="Plain",
        enabled=True,
        max_autonomy="read_only",
        source="free_prompt",
    )
    db.add(block)
    await db.flush()
    patch = (
        {field: skill_id}
        if field == "required_skill_id"
        else {
            "source": "library_skill",
            "source_skill_id": skill_id,
        }
    )
    with pytest.raises(ValidationError) as exc_info:
        await update_automation_block(admin, block.id, BlockUpdate(**patch))
    assert exc_info.value.status_code == 400
    assert "does not reference a known skill" in str(exc_info.value)


# ---------------------------------------------------------------------------
# update_automation_block()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_automation_block_persists_changes_and_writes_audit_action(session_factory):
    """update_automation_block() applies the patch AND writes an
    AUTOMATION_BLOCK_UPDATED audit_admin_actions row with the passed actor."""
    admin = await _make_committed_admin_user(session_factory)
    async with session_factory() as db:
        block = AutomationBlock(
            kind=AutomationBlockKind.ACTION,
            subtype="ai_step",
            display_name="Original Name",
            enabled=True,
            max_autonomy="read_only",
            source="free_prompt",
        )
        db.add(block)
        await db.commit()
        await db.refresh(block)
        block_id = block.id

        before = asyncio.all_tasks()
        result = await update_automation_block(
            admin, block_id, BlockUpdate(display_name="Renamed via Service", enabled=False)
        )
        await asyncio.gather(*(asyncio.all_tasks() - before))

    assert result.display_name == "Renamed via Service"
    assert result.enabled is False

    async with session_factory() as s:
        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_UPDATED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected an AUTOMATION_BLOCK_UPDATED audit row"
        assert audit_row.confirmed_payload["block_id"] == str(block_id)
        assert audit_row.confirmed_payload["changes"] == {
            "display_name": "Renamed via Service",
            "enabled": False,
        }


@pytest.mark.asyncio
async def test_update_automation_block_unknown_id_raises_not_found_error(db):
    admin = await _make_admin_user(db)

    with pytest.raises(NotFoundError):
        await update_automation_block(admin, uuid.uuid4(), BlockUpdate(display_name="irrelevant"))


@pytest.mark.asyncio
async def test_update_automation_block_invalid_effective_pair_raises_validation_error_422(db):
    """Patching only `kind` to a value invalid for the block's existing
    `subtype` raises ValidationError(status_code=422) — the EFFECTIVE-pair
    check that can only happen after fetching the row."""
    admin = await _make_admin_user(db)
    block = await _make_block(db, kind=AutomationBlockKind.ACTION, subtype="ai_step")

    with pytest.raises(ValidationError) as exc_info:
        await update_automation_block(admin, block.id, BlockUpdate(kind="trigger"))

    assert exc_info.value.status_code == 422

    await db.refresh(block)
    assert block.kind == AutomationBlockKind.ACTION
    assert block.subtype == "ai_step"


# ---------------------------------------------------------------------------
# delete_automation_block()
# ---------------------------------------------------------------------------


async def _make_automation_with_step(
    db: AsyncSession,
    block: AutomationBlock,
    owner: User,
    *,
    display_name: str | None = None,
) -> tuple[Automation, AutomationStep]:
    """Create an Automation + AutomationStep that references *block*."""
    automation = Automation(
        user_id=owner.id,
        display_name=display_name or f"automation-{uuid.uuid4()}",
    )
    db.add(automation)
    await db.flush()

    step = AutomationStep(
        automation_id=automation.id,
        block_id=block.id,
        role="action",
        position=0,
        params={},
    )
    db.add(step)
    await db.flush()
    return automation, step


@pytest.mark.asyncio
async def test_delete_automation_block_referenced_by_step_raises_conflict_error(db):
    """delete_automation_block() on a block referenced by an automation_step
    raises ConflictError (NOT HTTPException) and deletes nothing."""
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="In Use Block")
    _, step = await _make_automation_with_step(db, block, admin)
    assert step.block_id == block.id  # sanity

    with pytest.raises(ConflictError) as exc_info:
        await delete_automation_block(admin, block.id)

    assert "1 automation step(s)" in str(exc_info.value)

    still_there = await db.get(AutomationBlock, block.id)
    assert still_there is not None


@pytest.mark.asyncio
async def test_delete_automation_block_writes_audit_action(session_factory):
    """delete_automation_block() removes the row AND writes an
    AUTOMATION_BLOCK_DELETED audit_admin_actions row with the passed actor."""
    admin = await _make_committed_admin_user(session_factory)
    async with session_factory() as db:
        block = AutomationBlock(
            kind=AutomationBlockKind.ACTION,
            subtype="ai_step",
            display_name="Delete Me via Service",
            enabled=True,
        )
        db.add(block)
        await db.commit()
        await db.refresh(block)
        block_id = block.id

        before = asyncio.all_tasks()
        await delete_automation_block(admin, block_id)
        await asyncio.gather(*(asyncio.all_tasks() - before))

    async with session_factory() as s:
        deleted = await s.get(AutomationBlock, block_id)
        assert deleted is None

        audit_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_DELETED.value,
            )
        )
        audit_row = audit_result.scalar_one_or_none()
        assert audit_row is not None, "expected an AUTOMATION_BLOCK_DELETED audit row"
        assert audit_row.confirmed_payload["block_id"] == str(block_id)
        assert audit_row.confirmed_payload["display_name"] == "Delete Me via Service"


# ---------------------------------------------------------------------------
# used_in / used_in_names — the Blocks editor's "used in N
# automations" rail subtitle + "Used in" chip list. One extra query for the
# WHOLE list (list_automation_blocks) or ONE block (get_automation_block),
# never N+1 — see backend.services.automation_blocks._usage_by_block.
# Deterministic ORDER BY, and used_in_names
# capped to AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT, used_in stays the true
# total) get their own tests further down this section.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_automation_blocks_used_in_zero_for_unreferenced_block(db):
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="Unused Block")

    results = await list_automation_blocks(admin)

    result = next(r for r in results if r.id == block.id)
    assert result.used_in == 0
    assert result.used_in_names == []


@pytest.mark.asyncio
async def test_list_automation_blocks_used_in_counts_one_automation(db):
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="Once Used")
    automation, _ = await _make_automation_with_step(db, block, admin)

    results = await list_automation_blocks(admin)

    result = next(r for r in results if r.id == block.id)
    assert result.used_in == 1
    assert result.used_in_names == [automation.display_name]


@pytest.mark.asyncio
async def test_list_automation_blocks_used_in_counts_distinct_automations(db):
    """A block referenced by steps in TWO separate automations counts 2, not
    the number of referencing automation_steps rows (a block could in
    principle be referenced by more than one step of the SAME automation —
    used_in counts distinct automations, matching the design's "used in N
    automations" wording, not "used in N steps")."""
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="Twice Used")
    automation_a, _ = await _make_automation_with_step(db, block, admin)
    automation_b, _ = await _make_automation_with_step(db, block, admin)

    results = await list_automation_blocks(admin)

    result = next(r for r in results if r.id == block.id)
    assert result.used_in == 2
    assert set(result.used_in_names) == {automation_a.display_name, automation_b.display_name}


@pytest.mark.asyncio
async def test_list_automation_blocks_used_in_does_not_conflate_different_blocks(db):
    """Two blocks, each used by a different automation — each block's
    used_in/used_in_names must reflect only ITS OWN usage, not the other's
    (a correctness check on the per-block grouping in _usage_by_block)."""
    admin = await _make_admin_user(db)
    block_a = await _make_block(db, display_name="Block A")
    block_b = await _make_block(db, display_name="Block B")
    automation_a, _ = await _make_automation_with_step(db, block_a, admin)
    automation_b, _ = await _make_automation_with_step(db, block_b, admin)

    results = await list_automation_blocks(admin)

    result_a = next(r for r in results if r.id == block_a.id)
    result_b = next(r for r in results if r.id == block_b.id)
    assert result_a.used_in_names == [automation_a.display_name]
    assert result_b.used_in_names == [automation_b.display_name]


@pytest.mark.asyncio
async def test_list_automation_blocks_used_in_names_ordered_by_display_name(db):
    """``used_in_names`` is ordered by automation display name, not by join/insertion order —
    created here in
    reverse-alphabetical order specifically so a non-deterministic (e.g.
    unordered-join) implementation would very likely produce a different
    order, while the actual ORDER BY always sorts them ascending regardless
    of creation order."""
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="Ordered Usage")
    await _make_automation_with_step(db, block, admin, display_name="Zebra Automation")
    await _make_automation_with_step(db, block, admin, display_name="Mango Automation")
    await _make_automation_with_step(db, block, admin, display_name="Apple Automation")

    results = await list_automation_blocks(admin)

    result = next(r for r in results if r.id == block.id)
    assert result.used_in_names == ["Apple Automation", "Mango Automation", "Zebra Automation"]


@pytest.mark.asyncio
async def test_list_automation_blocks_used_in_names_capped_but_used_in_stays_the_true_total(db):
    """``used_in_names`` is capped to ``AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT``
    (the list is unbounded input to the admin
    assistant's prompt via ``list_automation_blocks``); ``used_in`` stays the
    TRUE total distinct-automation count regardless, so it can exceed
    ``len(used_in_names)`` for a heavily-used block. Names are zero-padded
    (`"automation-00"`..) so alphabetical order matches creation/numeric
    order, proving the kept names are the alphabetically-FIRST N (per the
    ordering), not an arbitrary subset."""
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="Heavily Used")
    total = AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT + 5
    for i in range(total):
        await _make_automation_with_step(db, block, admin, display_name=f"automation-{i:02d}")

    results = await list_automation_blocks(admin)

    result = next(r for r in results if r.id == block.id)
    assert result.used_in == total
    assert len(result.used_in_names) == AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT
    assert result.used_in_names == [
        f"automation-{i:02d}" for i in range(AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT)
    ]


@pytest.mark.asyncio
async def test_get_automation_block_used_in_matches_list(db):
    admin = await _make_admin_user(db)
    block = await _make_block(db, display_name="Fetched With Usage")
    automation, _ = await _make_automation_with_step(db, block, admin)

    result = await get_automation_block(admin, block.id)

    assert result.used_in == 1
    assert result.used_in_names == [automation.display_name]


@pytest.mark.asyncio
async def test_update_automation_block_response_reflects_current_usage(db):
    """update_automation_block()'s returned BlockResponse also carries
    used_in/used_in_names for the block's CURRENT usage — not left at the
    zero-value default, which would make the detail pane's "Used in" chips
    disappear immediately after any edit until the next full reload."""
    admin = await _make_admin_user(db)
    # trigger/scheduled, not the default action/ai_step — ai_step requires a
    # `source` (validate_ai_step_source_pairing) that this helper doesn't
    # set, which is orthogonal to what this test is pinning.
    block = await _make_block(
        db,
        kind=AutomationBlockKind.TRIGGER,
        subtype="scheduled",
        display_name="Edited While In Use",
        max_autonomy=None,
    )
    automation, _ = await _make_automation_with_step(db, block, admin)

    result = await update_automation_block(
        admin, block.id, BlockUpdate(display_name="Edited While In Use (renamed)")
    )

    assert result.used_in == 1
    assert result.used_in_names == [automation.display_name]


async def _count_statements_for_list_blocks() -> int:
    """Run ``list_automation_blocks()`` against a fresh session published via
    ``_current_test_session`` (mirrors ``test_mcp_servers_service.py``'s
    identical helper, added), counting every SQL statement
    issued between clearing the log and returning."""
    engine = create_async_engine(ASYNC_URL)
    query_log: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        query_log.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        async with engine.connect() as conn:
            await conn.begin()
            session = AsyncSession(bind=conn, expire_on_commit=False)
            token = _current_test_session.set(session)
            try:
                admin = await _make_admin_user(session)
                query_log.clear()  # only count statements from the call below
                await list_automation_blocks(admin)
            finally:
                _current_test_session.reset(token)
                await session.close()
                await conn.rollback()
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", _capture)
        await engine.dispose()

    return len(query_log)


@pytest.mark.asyncio
async def test_list_automation_blocks_used_in_is_o1_statements(session_factory):
    """The DoD: list_automation_blocks()'s statement count does not scale
    with the number of blocks or how many automations use them — ONE query
    for the blocks themselves + ONE for usage, regardless of N (the
    discipline, counted for real via a
    ``before_cursor_execute`` listener, not inferred from timing)."""

    async def _seed(n_blocks: int, automations_per_block: int) -> None:
        async with session_factory() as s:
            admin = await _make_admin_user(s)
            for i in range(n_blocks):
                block = await _make_block(s, display_name=f"o1-block-{uuid.uuid4()}-{i}")
                for _ in range(automations_per_block):
                    await _make_automation_with_step(s, block, admin)
            await s.commit()

    await _seed(n_blocks=1, automations_per_block=1)
    few_count = await _count_statements_for_list_blocks()

    await _seed(n_blocks=10, automations_per_block=3)
    many_count = await _count_statements_for_list_blocks()

    assert many_count == few_count, (
        f"statement count scaled with block/usage count: {few_count} statements with a handful "
        f"of blocks vs {many_count} statements with many more — list_automation_blocks is no "
        "longer O(1)"
    )
    assert few_count <= 3, f"expected a small constant number of statements, got {few_count}"
