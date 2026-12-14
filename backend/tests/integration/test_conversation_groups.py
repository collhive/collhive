"""The sidebar's persona-partitioned conversation view (decision
2026-10-20): ``GET /api/conversations/groups``, ``GET .../groups/{key}`` and
``DELETE .../groups/{key}``.

Transactional harness (like ``test_persona_history_api.py``): the services
open their sessions through the seam, which joins the ``db`` fixture's
transaction, so assertions read exactly what the routes wrote.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import backend.services._conversations_persistence as persistence_module
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationBlock,
    AutomationInstance,
    AutomationRun,
    AutomationRunDelivery,
    AutomationStep,
)
from backend.db.models.conversations import Conversation, ConversationPersona, MessageAttachment
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaAutomation, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services._conversations_persistence import (
    create_conversation,
    persist_message_attachments,
    persist_user_message,
)
from backend.tests.fixtures.persona_access import connect, set_persona_models
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
NOW = datetime.now(UTC)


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


class _Spy:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete(self, key, *, row=None):
        self.deleted.append(key)


# --- builders ---------------------------------------------------------------


async def _user(db: AsyncSession) -> User:
    user = User(
        email=f"user-{uuid.uuid4()}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _persona(
    db: AsyncSession, user: User | None, name: str, order: int, *, enabled: bool = True
) -> Persona:
    """A persona, connected to *user* (when given), created *order* minutes
    into a fixed timeline so the picker order is deterministic."""
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://api.example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id, model_identifier=f"m-{uuid.uuid4()}", display_name="M"
    )
    db.add(model)
    await db.flush()
    persona = Persona(
        name=name,
        enabled=enabled,
        created_at=NOW - timedelta(days=1) + timedelta(minutes=order),
    )
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model.id)
    if user is not None:
        await connect(db, user.id, persona.id)
    return persona


async def _conv(
    db: AsyncSession,
    user: User,
    title: str,
    personas: list[Persona],
    *,
    minutes_ago: int = 0,
    pinned: bool = False,
) -> Conversation:
    conv = await create_conversation(db, user.id, title=title)
    conv.last_message_at = NOW - timedelta(minutes=minutes_ago)
    conv.pinned = pinned
    for position, persona in enumerate(personas):
        db.add(
            ConversationPersona(conversation_id=conv.id, persona_id=persona.id, position=position)
        )
    await db.flush()
    return conv


async def _run_log(
    db: AsyncSession,
    user: User,
    title: str,
    *,
    persona: Persona | None,
    own_persona: Persona | None = None,
    minutes_ago: int = 0,
) -> Conversation:
    """An automation instance's monitoring conversation. With *persona*, the
    blueprint is an admin blueprint that persona offers; without, the user's
    own automation, which belongs to *own_persona*."""
    conv = await create_conversation(db, user.id, title=title)
    conv.last_message_at = NOW - timedelta(minutes=minutes_ago)
    blueprint = Automation(
        user_id=None if persona is not None else user.id,
        persona_id=own_persona.id if persona is None and own_persona is not None else None,
        display_name=f"bp-{title}",
    )
    db.add(blueprint)
    await db.flush()
    if persona is not None:
        db.add(PersonaAutomation(persona_id=persona.id, automation_id=blueprint.id))
    db.add(
        AutomationInstance(
            blueprint_id=blueprint.id,
            user_id=user.id,
            status=AutomationStatus.ACTIVE,
            enabled=True,
            conversation_id=conv.id,
        )
    )
    await db.flush()
    return conv


async def _deliveries(
    db: AsyncSession,
    user: User,
    persona: Persona,
    count: int,
    *,
    start_minutes_ago: int,
    selected: list[Persona] | None = None,
) -> list[Conversation]:
    """*count* automation result threads of one own automation on *persona*,
    newest first, each delivered by its own run."""
    automation = Automation(user_id=user.id, persona_id=persona.id, display_name="digest")
    db.add(automation)
    block = AutomationBlock(
        kind="delivery", subtype="chat", display_name="Chat", config={}, parameter_schema={}
    )
    db.add(block)
    await db.flush()
    step = AutomationStep(
        automation_id=automation.id, block_id=block.id, role=StepRole.DELIVERY, position=0
    )
    instance = AutomationInstance(
        blueprint_id=automation.id, user_id=user.id, status=AutomationStatus.ACTIVE, enabled=True
    )
    db.add_all([step, instance])
    await db.flush()
    threads = []
    for i in range(count):
        thread = await _conv(
            db, user, f"result{i}", selected or [persona], minutes_ago=start_minutes_ago + i
        )
        run = AutomationRun(
            instance_id=instance.id,
            trigger=AutomationTrigger.SCHEDULED,
            status=AutomationRunStatus.SUCCESS,
            started_at=NOW - timedelta(minutes=start_minutes_ago + i),
        )
        db.add(run)
        await db.flush()
        db.add(AutomationRunDelivery(run_id=run.id, step_id=step.id, conversation_id=thread.id))
        threads.append(thread)
    await db.flush()
    return threads


def _client(user: User) -> AsyncClient:
    app = create_app()

    async def override():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _groups(user: User, **params) -> dict[str, dict]:
    async with _client(user) as client:
        resp = await client.get("/api/conversations/groups", params=params)
    assert resp.status_code == 200, resp.text
    return {g["key"]: g for g in resp.json()}


def _ids(group: dict) -> list[str]:
    return [c["id"] for c in group["conversations"]]


# --- grouping ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_conversation_lands_in_exactly_one_group(db):
    user = await _user(db)
    analyst = await _persona(db, user, "Analyst", 0)
    planner = await _persona(db, user, "Planner", 1)
    disabled = await _persona(db, user, "Retired", 2, enabled=False)
    solo_a = await _conv(db, user, "solo a", [analyst])
    solo_o = await _conv(db, user, "solo o", [planner])
    both = await _conv(db, user, "both", [planner, analyst])
    legacy = await _conv(db, user, "legacy", [])
    gone = await _conv(db, user, "gone", [disabled])
    await db.commit()

    groups = await _groups(user)

    assert list(groups) == [
        f"p:{analyst.id}",
        f"p:{planner.id}",
        "c:" + ",".join(sorted([str(analyst.id), str(planner.id)])),
        "other",
    ]
    assert _ids(groups[f"p:{analyst.id}"]) == [str(solo_a.id)]
    assert _ids(groups[f"p:{planner.id}"]) == [str(solo_o.id)]
    combined = next(g for g in groups.values() if g["kind"] == "combined")
    assert _ids(combined) == [str(both.id)]
    # Named in the persona-picker order, not the order the conversation selected them.
    assert combined["name"] == "Analyst & Planner"
    assert combined["persona_ids"] == [str(analyst.id), str(planner.id)]
    other = groups["other"]
    assert other["name"] == "Other conversations"
    assert sorted(_ids(other)) == sorted([str(legacy.id), str(gone.id)])
    everything = [i for g in groups.values() for i in _ids(g)]
    assert len(everything) == len(set(everything)) == 5


@pytest.mark.asyncio
async def test_three_persona_combined_name_and_partly_unreachable_selection(db):
    user = await _user(db)
    a = await _persona(db, user, "A", 0)
    b = await _persona(db, user, "B", 1)
    c = await _persona(db, user, "C", 2)
    d = await _persona(db, user, "D", 3, enabled=False)
    await _conv(db, user, "three", [c, a, b])
    # B and D dropped out of reach for this one: it is "A, with C" -> reachable set {A, C}
    await _conv(db, user, "two", [a, d, c])
    # Only D selected + A: reachable subset is just A.
    partly = await _conv(db, user, "partly", [d, a])
    await db.commit()

    groups = await _groups(user)
    names = {g["name"] for g in groups.values()}
    assert "A, B & C" in names
    assert "A & C" in names
    assert _ids(groups[f"p:{a.id}"]) == [str(partly.id)]


@pytest.mark.asyncio
async def test_pinned_first_then_newest(db):
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    newest = await _conv(db, user, "newest", [p], minutes_ago=1)
    oldest_pinned = await _conv(db, user, "oldest pinned", [p], minutes_ago=90, pinned=True)
    middle = await _conv(db, user, "middle", [p], minutes_ago=30)
    await db.commit()

    group = (await _groups(user))[f"p:{p.id}"]
    assert _ids(group) == [str(oldest_pinned.id), str(newest.id), str(middle.id)]
    assert group["total"] == 3
    assert group["deletable_count"] == 2


@pytest.mark.asyncio
async def test_combined_groups_ordered_by_most_recent_activity(db):
    user = await _user(db)
    a = await _persona(db, user, "A", 0)
    b = await _persona(db, user, "B", 1)
    c = await _persona(db, user, "C", 2)
    await _conv(db, user, "ab", [a, b], minutes_ago=50)
    await _conv(db, user, "bc", [b, c], minutes_ago=5)
    await db.commit()

    async with _client(user) as client:
        resp = await client.get("/api/conversations/groups")
    assert [g["name"] for g in resp.json()] == ["B & C", "A & B"]


@pytest.mark.asyncio
async def test_run_log_is_listed_under_the_blueprint_persona_and_flagged(db):
    user = await _user(db)
    first = await _persona(db, user, "First", 0)
    second = await _persona(db, user, "Second", 1)
    # Offered by both: the owner reaches it through the first in picker order.
    log = await _run_log(db, user, "digest", persona=second)
    blueprint_id = (
        await db.execute(
            select(AutomationInstance.blueprint_id).where(
                AutomationInstance.conversation_id == log.id
            )
        )
    ).scalar_one()
    db.add(PersonaAutomation(persona_id=first.id, automation_id=blueprint_id))
    own_log = await _run_log(db, user, "my own", persona=None, own_persona=second)
    await db.commit()

    groups = await _groups(user)
    row = groups[f"p:{first.id}"]["conversations"][0]
    assert row["id"] == str(log.id)
    assert row["is_monitoring"] is True
    assert row["automation_id"] == str(blueprint_id)
    # the blueprint log is not under Second (it is under First) — only the own log is
    assert _ids(groups[f"p:{second.id}"]) == [str(own_log.id)]
    # An own automation's run log lands in ITS persona's group.
    assert _ids(groups[f"p:{second.id}"]) == [str(own_log.id)]
    assert "other" not in groups


@pytest.mark.asyncio
async def test_own_automation_run_log_of_an_unreachable_persona_is_in_other(db):
    user = await _user(db)
    mine = await _persona(db, user, "Mine", 0)
    gone = await _persona(db, user, "Gone", 1)
    off = await _persona(db, user, "Off", 2)
    on_gone = await _run_log(db, user, "disconnected", persona=None, own_persona=gone)
    on_off = await _run_log(db, user, "disabled", persona=None, own_persona=off)
    on_mine = await _run_log(db, user, "fine", persona=None, own_persona=mine)
    await db.execute(
        UserPersona.__table__.delete().where(
            UserPersona.user_id == user.id, UserPersona.persona_id == gone.id
        )
    )
    off.enabled = False
    await db.commit()

    groups = await _groups(user)
    assert _ids(groups[f"p:{mine.id}"]) == [str(on_mine.id)]
    assert sorted(_ids(groups["other"])) == sorted([str(on_gone.id), str(on_off.id)])


@pytest.mark.asyncio
async def test_another_users_conversations_are_never_listed(db):
    user = await _user(db)
    other_user = await _user(db)
    p = await _persona(db, user, "Shared", 0)
    await connect(db, other_user.id, p.id)
    mine = await _conv(db, user, "mine", [p])
    theirs = await _conv(db, other_user, "theirs", [p])
    await db.commit()

    groups = await _groups(user)
    everything = [i for g in groups.values() for i in _ids(g)]
    assert everything == [str(mine.id)]
    async with _client(user) as client:
        page = await client.get(f"/api/conversations/groups/p:{p.id}")
    assert [c["id"] for c in page.json()["conversations"]] == [str(mine.id)]
    assert str(theirs.id) not in page.text


# --- pagination -------------------------------------------------------------


@pytest.mark.asyncio
async def test_cursor_pages_cover_the_group_once_pinned_first(db):
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    convs = [await _conv(db, user, f"c{i}", [p], minutes_ago=i + 1) for i in range(12)]
    # Pinned, but oldest: still first.
    pinned = await _conv(db, user, "pinned", [p], minutes_ago=500, pinned=True)
    await db.commit()
    expected = [str(pinned.id)] + [str(c.id) for c in convs]

    group = (await _groups(user, limit=5))[f"p:{p.id}"]
    assert group["total"] == 13
    seen = _ids(group)
    cursor = group["next_cursor"]
    # The first page carries the pin on top of its 5.
    assert len(seen) == 6 and cursor is not None
    async with _client(user) as client:
        while cursor is not None:
            resp = await client.get(
                f"/api/conversations/groups/p:{p.id}", params={"cursor": cursor, "limit": 5}
            )
            assert resp.status_code == 200
            body = resp.json()
            seen += [c["id"] for c in body["conversations"]]
            cursor = body["next_cursor"]
    assert seen == expected


@pytest.mark.asyncio
async def test_first_page_carries_every_pin_plus_the_newest_unpinned(db):
    """Pins ride along on the first page instead of taking slots, so
    the loaded rows always hold the newest unpinned conversations."""
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    pins = [
        await _conv(db, user, f"pin{i}", [p], minutes_ago=5000 + i, pinned=True) for i in range(3)
    ]
    fresh = [await _conv(db, user, f"f{i}", [p], minutes_ago=i + 1) for i in range(12)]
    await db.commit()

    group = (await _groups(user, limit=10))[f"p:{p.id}"]
    assert group["total"] == 15
    # Pinned first (newest pin first), then the 10 newest unpinned.
    assert _ids(group) == [str(c.id) for c in pins] + [str(c.id) for c in fresh[:10]]
    assert group["next_cursor"] is not None

    async with _client(user) as client:
        resp = await client.get(
            f"/api/conversations/groups/p:{p.id}", params={"cursor": group["next_cursor"]}
        )
    body = resp.json()
    # The next page continues with no gap and no duplicate, unpinned only.
    assert [c["id"] for c in body["conversations"]] == [str(c.id) for c in fresh[10:]]
    assert body["next_cursor"] is None


async def _walk(user: User, key: str, first: dict, limit: int) -> list[list[str]]:
    """Every page of a group by cursor, starting from its first page."""
    pages = [_ids(first)]
    cursor = first["next_cursor"]
    while cursor is not None:
        async with _client(user) as client:
            resp = await client.get(
                f"/api/conversations/groups/{key}", params={"cursor": cursor, "limit": limit}
            )
        body = resp.json()
        pages.append([c["id"] for c in body["conversations"]])
        cursor = body["next_cursor"]
    return pages


@pytest.mark.asyncio
async def test_persona_group_pages_hold_limit_plain_rows_with_bounded_deliveries(db):
    """A persona group counts its automation result threads apart
    (``delivery_count``, a run log is not one); a page holds ``limit`` plain
    rows with at most ``limit`` newer delivery threads riding along (the newest;
    the rest are skipped, not the page end), and the cursor never repeats a row."""
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    results = await _deliveries(db, user, p, 8, start_minutes_ago=1)
    log = await _run_log(db, user, "log", persona=None, own_persona=p, minutes_ago=0)
    plain = [await _conv(db, user, f"c{i}", [p], minutes_ago=100 + i) for i in range(5)]
    await db.commit()

    group = (await _groups(user, limit=3))[f"p:{p.id}"]
    assert group["total"] == 14
    assert group["delivery_count"] == 8
    assert group["run_log_count"] == 1
    pages = await _walk(user, f"p:{p.id}", group, 3)
    flat = [i for page in pages for i in page]
    assert len(flat) == len(set(flat))
    # Every plain row (and the run log) is returned, in order, whatever deliveries
    # were skipped; the log rides outside the page size, so the
    # first page holds the log + 3 plain rows + 3 newest riders.
    plain_ids = [str(log.id)] + [str(c.id) for c in plain]
    assert [i for i in flat if i in set(plain_ids)] == plain_ids
    assert pages[0] == [str(log.id)] + [str(c.id) for c in results[:3]] + [
        str(c.id) for c in plain[:3]
    ]


@pytest.mark.asyncio
async def test_run_log_of_a_listed_automation_rides_page_one_and_is_counted_apart(db):
    """A run log whose automation is on the persona card is counted
    in ``run_log_count`` (not Recent conversations), rides on the FIRST page
    wherever it sorts (outside the page size) and is never repeated or skipped
    by the later pages, which are unchanged otherwise."""
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    plain = [await _conv(db, user, f"c{i}", [p], minutes_ago=10 + i) for i in range(7)]
    # The OLDEST row of the group: it sorts after every plain chat.
    log = await _run_log(db, user, "log", persona=None, own_persona=p, minutes_ago=500)
    await db.commit()

    group = (await _groups(user, limit=3))[f"p:{p.id}"]
    assert group["total"] == 8 and group["run_log_count"] == 1
    assert group["delivery_count"] == 0
    assert group["deletable_count"] == 7
    pages = await _walk(user, f"p:{p.id}", group, 3)
    flat = [i for page in pages for i in page]
    assert sorted(flat) == sorted([str(log.id)] + [str(c.id) for c in plain])
    assert len(flat) == len(set(flat))
    assert str(log.id) in pages[0]
    assert all(str(log.id) not in page for page in pages[1:])
    assert [i for i in flat if i != str(log.id)] == [str(c.id) for c in plain]
    # A group of only a run log is one page.
    q = await _persona(db, user, "Q", 1)
    only = await _run_log(db, user, "only", persona=None, own_persona=q)
    await db.commit()
    only_group = (await _groups(user, limit=3))[f"p:{q.id}"]
    assert _ids(only_group) == [str(only.id)]
    assert only_group["next_cursor"] is None and only_group["run_log_count"] == 1


@pytest.mark.asyncio
async def test_run_log_whose_automation_is_off_the_card_stays_a_recent_row(db):
    """A dormant own automation's run log is in "Other" with no
    ``run_log_count``, so it is still listed; combined groups are unchanged."""
    user = await _user(db)
    mine = await _persona(db, user, "Mine", 0)
    gone = await _persona(db, user, "Gone", 1)
    on_gone = await _run_log(db, user, "dormant", persona=None, own_persona=gone)
    on_mine = await _run_log(db, user, "fine", persona=None, own_persona=mine)
    both = await _conv(db, user, "both", [mine, gone])
    await db.execute(
        UserPersona.__table__.delete().where(
            UserPersona.user_id == user.id, UserPersona.persona_id == gone.id
        )
    )
    await db.commit()

    groups = await _groups(user)
    assert groups[f"p:{mine.id}"]["run_log_count"] == 1
    assert _ids(groups["other"]) == [str(on_gone.id)]
    assert groups["other"]["run_log_count"] == 0
    assert groups["other"]["total"] == 1
    # `both` selected Gone too, which is no longer reachable: it is Mine's.
    assert sorted(_ids(groups[f"p:{mine.id}"])) == sorted([str(on_mine.id), str(both.id)])


@pytest.mark.asyncio
async def test_combined_group_run_log_count_is_zero_and_rows_unchanged(db):
    user = await _user(db)
    a = await _persona(db, user, "A", 0)
    b = await _persona(db, user, "B", 1)
    conv = await _conv(db, user, "ab", [a, b])
    await db.commit()
    groups = await _groups(user)
    key = next(k for k in groups if k.startswith("c:"))
    assert groups[key]["run_log_count"] == 0
    assert _ids(groups[key]) == [str(conv.id)]


@pytest.mark.asyncio
async def test_persona_automations_and_automation_expose_the_run_log_conversation(db):
    """The card's automation row and the automation's own page read
    the run log's conversation id (None when the automation has none yet)."""
    from backend.services.employee_personas import list_accessible_personas

    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    log = await _run_log(db, user, "log", persona=None, own_persona=p)
    await _deliveries(db, user, p, 1, start_minutes_ago=1)
    await db.commit()

    personas = await list_accessible_personas(user.id)
    by_name = {a.display_name: a for a in personas[0].automations}
    assert by_name["bp-log"].run_log_conversation_id == log.id
    assert by_name["digest"].run_log_conversation_id is None
    async with _client(user) as client:
        resp = await client.get("/api/automations")
    out = {a["display_name"]: a for a in resp.json()}
    assert out["bp-log"]["run_log_conversation_id"] == str(log.id)
    assert out["digest"]["run_log_conversation_id"] is None


@pytest.mark.asyncio
async def test_hourly_deliveries_newer_than_plain_chats_do_not_push_them_off_page_one(db):
    """The common case: 300 delivery threads newer than 12 plain chats. The first
    page holds 10 plain chats and at most 10 deliveries; the cursor reaches the
    other 2 chats and never repeats one."""
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    results = await _deliveries(db, user, p, 300, start_minutes_ago=1)
    plain = [await _conv(db, user, f"c{i}", [p], minutes_ago=1000 + i) for i in range(12)]
    await db.commit()

    group = (await _groups(user))[f"p:{p.id}"]
    plain_set = {str(c.id) for c in plain}
    delivery_set = {str(c.id) for c in results}
    first = _ids(group)
    assert [i for i in first if i in plain_set] == [str(c.id) for c in plain[:10]]
    assert len([i for i in first if i in delivery_set]) <= 10
    assert group["next_cursor"] is not None
    pages = await _walk(user, f"p:{p.id}", group, 10)
    flat = [i for page in pages for i in page]
    assert len(flat) == len(set(flat))
    assert [i for i in flat if i in plain_set] == [str(c.id) for c in plain]
    assert all(len(page) <= 20 for page in pages)


@pytest.mark.asyncio
async def test_first_page_of_a_group_of_only_deliveries_is_bounded_and_pages_on(db):
    """0 plain chats + 300 deliveries must not make
    the first page 300 rows (every sidebar load reads it in full)."""
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    results = await _deliveries(db, user, p, 300, start_minutes_ago=1)
    await db.commit()

    group = (await _groups(user))[f"p:{p.id}"]
    assert group["total"] == 300 and group["delivery_count"] == 300
    assert len(group["conversations"]) == 10
    assert group["next_cursor"] is not None
    pages = await _walk(user, f"p:{p.id}", group, 50)
    assert [i for page in pages for i in page] == [str(c.id) for c in results]
    assert all(len(page) <= 50 for page in pages[1:])


@pytest.mark.asyncio
async def test_combined_group_pages_deliveries_as_ordinary_rows(db):
    """Only persona groups get the delivery exemption: a combined group lists
    them as normal rows and pages exactly as it did before (limit rows a page)."""
    user = await _user(db)
    a = await _persona(db, user, "A", 0)
    b = await _persona(db, user, "B", 1)
    results = await _deliveries(db, user, a, 12, start_minutes_ago=1, selected=[a, b])
    await db.commit()

    key = f"c:{','.join(sorted([str(a.id), str(b.id)]))}"
    group = (await _groups(user, limit=5))[key]
    assert [len(p) for p in await _walk(user, key, group, 5)] == [5, 5, 2]
    assert _ids(group) == [str(c.id) for c in results[:5]]


@pytest.mark.asyncio
async def test_page_without_cursor_of_one_group_has_the_same_shape(db):
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    pinned = await _conv(db, user, "pin", [p], minutes_ago=900, pinned=True)
    fresh = [await _conv(db, user, f"f{i}", [p], minutes_ago=i + 1) for i in range(4)]
    await db.commit()
    async with _client(user) as client:
        resp = await client.get(f"/api/conversations/groups/p:{p.id}", params={"limit": 3})
    body = resp.json()
    assert [c["id"] for c in body["conversations"]] == [str(pinned.id)] + [
        str(c.id) for c in fresh[:3]
    ]
    assert body["next_cursor"] is not None


@pytest.mark.asyncio
async def test_a_group_with_no_pins_pages_as_before(db):
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    convs = [await _conv(db, user, f"c{i}", [p], minutes_ago=i + 1) for i in range(7)]
    await db.commit()
    group = (await _groups(user, limit=5))[f"p:{p.id}"]
    assert _ids(group) == [str(c.id) for c in convs[:5]]
    assert group["total"] == 7 and group["next_cursor"] is not None


@pytest.mark.asyncio
async def test_a_group_of_only_pins_is_one_page(db):
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    pins = [await _conv(db, user, f"p{i}", [p], minutes_ago=i + 1, pinned=True) for i in range(4)]
    await db.commit()
    group = (await _groups(user, limit=2))[f"p:{p.id}"]
    assert _ids(group) == [str(c.id) for c in pins]
    assert group["next_cursor"] is None and group["total"] == 4


@pytest.mark.asyncio
async def test_cursor_is_stable_when_a_newer_conversation_arrives_between_pages(db):
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    convs = [await _conv(db, user, f"c{i}", [p], minutes_ago=i + 1) for i in range(6)]
    await db.commit()

    group = (await _groups(user, limit=3))[f"p:{p.id}"]
    first_page = _ids(group)
    await _conv(db, user, "fresh", [p], minutes_ago=0)
    await db.commit()
    async with _client(user) as client:
        resp = await client.get(
            f"/api/conversations/groups/p:{p.id}", params={"cursor": group["next_cursor"]}
        )
    assert first_page + [c["id"] for c in resp.json()["conversations"]] == [
        str(c.id) for c in convs
    ]
    assert resp.json()["next_cursor"] is None


@pytest.mark.asyncio
async def test_bad_key_or_cursor_is_422_and_unreachable_persona_is_empty(db):
    user = await _user(db)
    stranger = await _persona(db, None, "Stranger", 0)
    await db.commit()
    async with _client(user) as client:
        assert (await client.get("/api/conversations/groups/nonsense")).status_code == 422
        assert (await client.get(f"/api/conversations/groups/c:{stranger.id}")).status_code == 422
        assert (
            await client.get("/api/conversations/groups/other", params={"cursor": "!!"})
        ).status_code == 422
        empty = await client.get(f"/api/conversations/groups/p:{stranger.id}")
        assert empty.status_code == 200
        assert empty.json() == {"conversations": [], "next_cursor": None}
        assert (await client.delete("/api/conversations/groups/nonsense")).status_code == 422


# --- group delete -----------------------------------------------------------


@pytest.mark.asyncio
async def test_group_delete_keeps_pinned_and_run_logs_and_other_groups(db, monkeypatch):
    user = await _user(db)
    other_user = await _user(db)
    a = await _persona(db, user, "A", 0)
    b = await _persona(db, user, "B", 1)
    await connect(db, other_user.id, a.id)
    doomed = await _conv(db, user, "doomed", [a], minutes_ago=3)
    doomed2 = await _conv(db, user, "doomed2", [a], minutes_ago=4)
    keep_pinned = await _conv(db, user, "pinned", [a], minutes_ago=5, pinned=True)
    keep_log = await _run_log(db, user, "log", persona=a, minutes_ago=6)
    in_b = await _conv(db, user, "in b", [b])
    combined = await _conv(db, user, "combined", [a, b])
    theirs = await _conv(db, other_user, "theirs", [a])
    msg = await persist_user_message(db, doomed, "with image")
    await persist_message_attachments(db, msg, [(_PNG_HEADER, "image/png")], user.id)
    keys = [
        k
        for k in (
            await db.execute(
                select(MessageAttachment.object_key).where(MessageAttachment.message_id == msg.id)
            )
        ).scalars()
    ]
    await db.commit()
    spy = _Spy()
    monkeypatch.setattr(persistence_module, "get_blob_store_for_backend", lambda backend: spy)

    group = (await _groups(user))[f"p:{a.id}"]
    assert group["total"] == 4 and group["deletable_count"] == 2
    async with _client(user) as client:
        resp = await client.delete(f"/api/conversations/groups/p:{a.id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted_count"] == 2
    assert sorted(body["deleted_ids"]) == sorted([str(doomed.id), str(doomed2.id)])
    assert sorted(spy.deleted) == sorted(k or "" for k in keys)

    survivors = set(
        (await db.execute(select(Conversation.id).where(Conversation.user_id == user.id))).scalars()
    )
    assert survivors == {keep_pinned.id, keep_log.id, in_b.id, combined.id}
    assert (await db.get(Conversation, theirs.id)) is not None


@pytest.mark.asyncio
async def test_persona_group_delete_keeps_result_threads_and_counts_without_them(db):
    """The persona card lists its automation result threads under
    Automations, not in Recent conversations, so its delete-all neither counts
    nor deletes them. A group that lists deliveries itself ("Other") still does."""
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    plain = [await _conv(db, user, f"c{i}", [p], minutes_ago=50 + i) for i in range(2)]
    results = await _deliveries(db, user, p, 3, start_minutes_ago=1)
    await db.commit()

    group = (await _groups(user))[f"p:{p.id}"]
    assert group["total"] == 5 and group["delivery_count"] == 3
    assert group["deletable_count"] == 2
    async with _client(user) as client:
        stale = await client.delete(
            f"/api/conversations/groups/p:{p.id}", params={"expected_count": 5}
        )
        assert stale.status_code == 409
        resp = await client.delete(
            f"/api/conversations/groups/p:{p.id}", params={"expected_count": 2}
        )
    assert resp.status_code == 200
    assert sorted(resp.json()["deleted_ids"]) == sorted(str(c.id) for c in plain)
    survivors = set(
        (await db.execute(select(Conversation.id).where(Conversation.user_id == user.id))).scalars()
    )
    assert survivors == {c.id for c in results}


@pytest.mark.asyncio
async def test_group_delete_of_a_persona_the_caller_cannot_reach_deletes_nothing(db):
    user = await _user(db)
    other_user = await _user(db)
    p = await _persona(db, other_user, "Theirs", 0)
    theirs = await _conv(db, other_user, "theirs", [p])
    await db.commit()
    async with _client(user) as client:
        resp = await client.delete(f"/api/conversations/groups/p:{p.id}")
    assert resp.json() == {"deleted_count": 0, "deleted_ids": []}
    assert (await db.get(Conversation, theirs.id)) is not None


@pytest.mark.asyncio
async def test_other_and_combined_group_delete(db):
    user = await _user(db)
    a = await _persona(db, user, "A", 0)
    b = await _persona(db, user, "B", 1)
    legacy = await _conv(db, user, "legacy", [])
    legacy_pinned = await _conv(db, user, "legacy pinned", [], pinned=True)
    both = await _conv(db, user, "both", [a, b])
    solo = await _conv(db, user, "solo", [a])
    await db.commit()

    combined_key = "c:" + ",".join(sorted([str(a.id), str(b.id)]))
    async with _client(user) as client:
        r1 = await client.delete("/api/conversations/groups/other")
        r2 = await client.delete(f"/api/conversations/groups/{combined_key}")
    assert r1.json()["deleted_ids"] == [str(legacy.id)]
    assert r2.json()["deleted_ids"] == [str(both.id)]
    survivors = set(
        (await db.execute(select(Conversation.id).where(Conversation.user_id == user.id))).scalars()
    )
    assert survivors == {legacy_pinned.id, solo.id}


# --- cursor validation, statement count, stale-count delete ----


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [b'[0, 1e400, "x"]', b'[0, NaN, "x"]', b'[0, Infinity, "x"]', b"[1, 2]", b"{}"],
)
async def test_crafted_cursor_is_422_not_500(db, payload):
    import base64

    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    await db.commit()
    cursor = base64.urlsafe_b64encode(payload).decode()
    async with _client(user) as client:
        resp = await client.get(f"/api/conversations/groups/p:{p.id}", params={"cursor": cursor})
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_group_list_statement_count_does_not_grow_with_group_count(db):
    from sqlalchemy import event

    user = await _user(db)
    personas = [await _persona(db, user, f"P{i}", i) for i in range(6)]
    for i, persona in enumerate(personas):
        for j in range(3):
            await _conv(db, user, f"c{i}-{j}", [persona], minutes_ago=i * 10 + j)
    await db.commit()

    def _non_decrypt(stmts: list[str]) -> int:
        # One title decryption per listed conversation is per-row by design
        # (as in the flat list); everything else must not grow with groups.
        return sum(1 for st in stmts if "pgp_sym_decrypt" not in st)

    statements: list[str] = []
    sync_engine = db.bind.sync_engine if db.bind is not None else db.get_bind()

    def on_execute(conn, cursor, statement, params, context, executemany):
        statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", on_execute)
    try:
        await _groups(user)
        few = _non_decrypt(statements)
        # Three combined groups and an Other group on top: more groups, same cost.
        for a, b in [(0, 1), (1, 2), (2, 3)]:
            await _conv(db, user, f"x{a}{b}", [personas[a], personas[b]])
        await _conv(db, user, "legacy", [])
        await db.commit()
        statements.clear()
        await _groups(user)
        many = _non_decrypt(statements)
    finally:
        event.remove(sync_engine, "before_cursor_execute", on_execute)
    assert few <= 16, few
    assert many <= few + 2, (few, many)


@pytest.mark.asyncio
async def test_group_delete_refuses_a_stale_expected_count_and_deletes_nothing(db):
    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    for i in range(3):
        await _conv(db, user, f"c{i}", [p], minutes_ago=i)
    await db.commit()
    async with _client(user) as client:
        stale = await client.delete(
            f"/api/conversations/groups/p:{p.id}", params={"expected_count": 2}
        )
        assert stale.status_code == 409
        assert "3" in stale.json()["detail"]
        left = (
            await db.execute(select(Conversation.id).where(Conversation.user_id == user.id))
        ).all()
        assert len(left) == 3
        ok = await client.delete(
            f"/api/conversations/groups/p:{p.id}", params={"expected_count": 3}
        )
    assert ok.status_code == 200 and ok.json()["deleted_count"] == 3


@pytest.mark.asyncio
async def test_delete_statement_itself_keeps_pinned_and_run_logs(db):
    from backend.services.conversations import delete_conversations_by_id

    user = await _user(db)
    p = await _persona(db, user, "P", 0)
    plain = await _conv(db, user, "plain", [p])
    pinned = await _conv(db, user, "pinned", [p], pinned=True)
    log = await _run_log(db, user, "log", persona=p)
    await db.commit()

    removed = await delete_conversations_by_id(
        user.id, [plain.id, pinned.id, log.id], keep_pinned_and_run_logs=True
    )
    assert removed == [plain.id]
    survivors = set(
        (await db.execute(select(Conversation.id).where(Conversation.user_id == user.id))).scalars()
    )
    assert survivors == {pinned.id, log.id}
