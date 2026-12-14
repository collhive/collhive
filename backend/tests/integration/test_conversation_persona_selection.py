"""Integration tests for first-turn conversation persona selection.

Covers ``backend/api/chat.py::_process_turn``'s new first-turn behaviour:

  1. A valid ``persona_ids`` selection — personas the caller is CONNECTED
     to — on the FIRST turn (no
     ``conversation_id`` in the frame — the frame that creates the
     conversation) is validated and persisted into ``conversation_personas``.
  2. An id outside the caller's connected set -> ``invalid_input``, and no
     conversation is created at all (validation runs BEFORE creation).
  3. A malformed id (not a UUID) -> ``invalid_input`` before anything is
     touched.
  4. No ``persona_ids`` at all (or an empty list) -> ``persona_required``,
     and no conversation is created: the selection is required
     (there is no automatic mode).
  5. ``persona_ids`` sent on a LATER turn (one that already carries a real
     ``conversation_id``) is silently ignored — the selection stays whatever
     the first turn set (or stays empty), never mutated by a later frame.

Uses the same "committed sessions, drive the real `_process_turn`, patch only
`Supervisor`" harness as ``test_failed_turn_persistence.py`` — necessary here
because the assertions are about what actually landed in
``conversation_personas`` across a real commit, not what a transactional
fixture would roll back.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import PersonaSelectionRequiredError, SupervisorResult
from backend.constants import (
    PERSONA_REQUIRED_DROPPED_OUT_DETAIL,
    PERSONA_REQUIRED_NEVER_SELECTED_DETAIL,
)
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Conversation, ConversationPersona, Message
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.persona_access import set_persona_models

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Fake transport (mirrors test_failed_turn_persistence.py's FakeWebSocket)
# ---------------------------------------------------------------------------


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


# ---------------------------------------------------------------------------
# Fixture builders (committed)
# ---------------------------------------------------------------------------


async def _make_user(maker: async_sessionmaker) -> User:
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _make_persona(maker: async_sessionmaker, *, name: str = "Sales Ops") -> Persona:
    # Uniquely suffixed: every persona here is committed and
    # never deleted, and the case-insensitive uniqueness index on shared
    # `personas.name` (migrations 0099/0108) means a repeated literal name
    # (several call sites below reuse "Sales Ops"/"Finance"/"Studio" for readability) would
    # collide with itself across tests AND across repeated suite runs.
    # Callers compare against the RETURNED persona's `.name`, never the
    # literal passed in here, so this is transparent to every assertion.
    name = f"{name}-{uuid.uuid4().hex[:8]}"
    async with maker() as session:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://api.example.com",
        )
        session.add(provider)
        await session.flush()
        model = LlmModel(
            provider_id=provider.id, model_identifier=f"model-{uuid.uuid4()}", display_name="M"
        )
        session.add(model)
        await session.flush()
        persona = Persona(name=name)
        session.add(persona)
        await session.flush()
        await set_persona_models(session, persona.id, model.id)
        await session.commit()
        await session.refresh(persona)
        return persona


async def _connect(maker: async_sessionmaker, user_id: uuid.UUID, persona_id: uuid.UUID) -> None:
    """Connect *user_id* to *persona_id* (``user_personas``)."""
    async with maker() as session:
        session.add(UserPersona(user_id=user_id, persona_id=persona_id))
        await session.commit()


async def _drain_background_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _fetch_conversations(maker: async_sessionmaker, user_id: uuid.UUID) -> list[Conversation]:
    async with maker() as session:
        rows = (
            (await session.execute(select(Conversation).where(Conversation.user_id == user_id)))
            .scalars()
            .all()
        )
        return list(rows)


async def _fetch_selected_persona_ids(
    maker: async_sessionmaker, conversation_id: uuid.UUID
) -> list[uuid.UUID]:
    """Ordered by ``position``, NOT ``created_at`` — every
    row from one ``persist_conversation_personas`` call shares a single
    transaction-constant ``now()``, so ``created_at`` alone cannot recover
    the client's selection order (Postgres makes no ordering guarantee among
    ties; only ``position`` does)."""
    async with maker() as session:
        rows = (
            await session.execute(
                select(ConversationPersona.persona_id)
                .where(ConversationPersona.conversation_id == conversation_id)
                .order_by(ConversationPersona.position)
            )
        ).all()
        return [r[0] for r in rows]


def _patched_supervisor(run_impl):
    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=run_impl)
    mock_cls = MagicMock(return_value=mock_sup)
    return patch("backend.api.chat.Supervisor", mock_cls)


async def _returns(**kwargs):
    result = SupervisorResult(response="ok", **kwargs)

    async def _impl(**_kwargs):
        return result

    return _impl


async def _run_first_turn(maker, user, data_extra, *, message="hello"):
    """Drive _process_turn for the FIRST turn (no conversation_id in the
    frame) against a committed session; return (ws, conversation_id | None)."""
    from backend.api import chat as chat_module

    ws = FakeWebSocket()
    run_impl = await _returns()

    async with maker() as db:
        with _patched_supervisor(run_impl):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": message, **data_extra},
            )
    await _drain_background_tasks()

    created = ws.frames_of_type("conversation_created")
    conv_id = uuid.UUID(created[0]["conversation_id"]) if created else None
    return ws, conv_id


async def _run_second_turn(maker, user, conversation_id, data_extra, *, message="follow-up"):
    from backend.api import chat as chat_module

    ws = FakeWebSocket()
    run_impl = await _returns()

    async with maker() as db:
        with _patched_supervisor(run_impl):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": message, "conversation_id": str(conversation_id), **data_extra},
            )
    await _drain_background_tasks()
    return ws


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_turn_valid_single_persona_selection_persisted(session_factory):
    """A single accessible persona_id on the first turn is validated and
    persisted into conversation_personas."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)

    ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(persona.id)]})

    assert conv_id is not None
    assert ws.frames_of_type("error") == []
    selected = await _fetch_selected_persona_ids(session_factory, conv_id)
    assert selected == [persona.id]


@pytest.mark.asyncio
async def test_first_turn_valid_several_personas_selection_persisted(session_factory):
    """Selecting several personas persists one row per persona, in order."""
    user = await _make_user(session_factory)
    persona_a = await _make_persona(session_factory, name="Sales Ops")
    persona_b = await _make_persona(session_factory, name="Finance")
    await _connect(session_factory, user.id, persona_a.id)
    await _connect(session_factory, user.id, persona_b.id)

    ws, conv_id = await _run_first_turn(
        session_factory, user, {"persona_ids": [str(persona_a.id), str(persona_b.id)]}
    )

    assert conv_id is not None
    selected = await _fetch_selected_persona_ids(session_factory, conv_id)
    assert selected == [persona_a.id, persona_b.id]


@pytest.mark.asyncio
async def test_first_turn_conversation_created_frame_carries_the_selection(session_factory):
    """The ``conversation_created`` frame itself carries
    the just-committed selection (server-authoritative) — not just the
    conversation_id — so the client has something to render the pinned
    strip from during the window before it can safely fetch
    ConversationDetail (see useChatEngine.ts/ChatScreen.tsx)."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory, name="Sales Ops")
    await _connect(session_factory, user.id, persona.id)

    ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(persona.id)]})

    assert conv_id is not None
    created = ws.frames_of_type("conversation_created")
    assert len(created) == 1
    assert created[0]["personas"] == [
        {"id": str(persona.id), "name": persona.name, "icon_url": None}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"persona_ids": []}], ids=["absent", "empty"])
async def test_first_turn_without_a_selection_is_refused_and_creates_nothing(
    session_factory, extra
):
    """The selection is required — a first frame
    with no persona_ids (absent or empty) gets a clean ``persona_required``
    error and NO conversation is created (there is no automatic mode across
    all personas any more)."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)

    ws, conv_id = await _run_first_turn(session_factory, user, extra)

    assert conv_id is None
    errors = ws.frames_of_type("error")
    assert len(errors) == 1
    assert errors[0]["code"] == "persona_required"
    assert ws.frames_of_type("conversation_created") == []
    assert await _fetch_conversations(session_factory, user.id) == []


@pytest.mark.asyncio
async def test_first_turn_three_personas_selection_order_preserved(session_factory):
    """Selection order survives being written and read
    back — three personas selected in order C, A, B come back in that SAME
    order, not creation order or id order, everywhere the selection is
    surfaced: the persisted rows, the conversation_created frame's own
    personas list, and ConversationSummary's chips. All three rows share one
    transaction-constant `created_at`, so this is only possible because
    `position` (not `created_at`) drives the ordering."""
    from backend.services.conversations import list_conversations

    user = await _make_user(session_factory)
    persona_c = await _make_persona(session_factory, name="Studio")
    persona_a = await _make_persona(session_factory, name="Sales Ops")
    persona_b = await _make_persona(session_factory, name="Finance")
    for p in (persona_c, persona_a, persona_b):
        await _connect(session_factory, user.id, p.id)

    ws, conv_id = await _run_first_turn(
        session_factory,
        user,
        {"persona_ids": [str(persona_c.id), str(persona_a.id), str(persona_b.id)]},
    )
    assert conv_id is not None

    # 1. Persisted rows, read back in `position` order.
    selected = await _fetch_selected_persona_ids(session_factory, conv_id)
    assert selected == [persona_c.id, persona_a.id, persona_b.id]

    # 2. The conversation_created frame itself.
    created = ws.frames_of_type("conversation_created")
    assert [p["id"] for p in created[0]["personas"]] == [
        str(persona_c.id),
        str(persona_a.id),
        str(persona_b.id),
    ]

    # 3. ConversationSummary's chips (personas_by_conversation).
    summaries = await list_conversations(user.id)
    assert [c.id for c in summaries[0].personas] == [persona_c.id, persona_a.id, persona_b.id]
    assert [c.name for c in summaries[0].personas] == [
        persona_c.name,
        persona_a.name,
        persona_b.name,
    ]


@pytest.mark.asyncio
async def test_first_turn_inaccessible_persona_rejected_and_no_conversation_created(
    session_factory,
):
    """A persona the caller is NOT connected to -> invalid_input, and —
    critically — NO conversation is created at all (validation runs BEFORE
    creation, so an invalid selection never leaves an orphan empty
    conversation)."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    # Deliberately no connection — the persona is not the caller's.

    ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(persona.id)]})

    assert conv_id is None
    error_frames = ws.frames_of_type("error")
    assert len(error_frames) == 1
    assert error_frames[0]["code"] == "invalid_input"
    assert ws.frames_of_type("conversation_created") == []

    conversations = await _fetch_conversations(session_factory, user.id)
    assert conversations == [], "an invalid selection must not leave an orphan conversation"


@pytest.mark.asyncio
async def test_first_turn_mixed_accessible_and_inaccessible_personas_rejected(
    session_factory,
):
    """A persona_ids frame where ONE id is
    reachable and the OTHER is not must still reject the WHOLE frame — this
    exercises the per-id check in resolve_validated_persona_selection (a
    mutation from `return None` to `continue` there once left the whole
    backend suite green). The user is connected to persona A only, so
    persona B must be the one that trips the per-id rejection."""
    user = await _make_user(session_factory)
    persona_a = await _make_persona(session_factory, name="Sales Ops")
    persona_b = await _make_persona(session_factory, name="Finance")
    await _connect(session_factory, user.id, persona_a.id)
    # Deliberately no connection to persona_b.

    ws, conv_id = await _run_first_turn(
        session_factory, user, {"persona_ids": [str(persona_a.id), str(persona_b.id)]}
    )

    assert conv_id is None
    error_frames = ws.frames_of_type("error")
    assert len(error_frames) == 1
    assert error_frames[0]["code"] == "invalid_input"
    assert ws.frames_of_type("conversation_created") == []

    conversations = await _fetch_conversations(session_factory, user.id)
    assert conversations == [], (
        "a mixed accessible/inaccessible selection must not create a conversation"
    )


@pytest.mark.asyncio
async def test_first_turn_unknown_persona_id_rejected(session_factory):
    """A well-formed but nonexistent persona_id is rejected the same way as
    an inaccessible one — both resolve to `None` from
    resolve_validated_persona_selection."""
    user = await _make_user(session_factory)

    ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(uuid.uuid4())]})

    assert conv_id is None
    assert ws.frames_of_type("error")[0]["code"] == "invalid_input"


@pytest.mark.asyncio
async def test_first_turn_malformed_persona_id_rejected_before_anything_else(session_factory):
    """A persona_ids entry that isn't even a UUID -> invalid_input, parsed
    and rejected before the turn does anything else (no conversation, no
    persisted message)."""
    user = await _make_user(session_factory)

    ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": ["not-a-uuid"]})

    assert conv_id is None
    assert ws.frames_of_type("error")[0]["code"] == "invalid_input"
    assert await _fetch_conversations(session_factory, user.id) == []


@pytest.mark.asyncio
async def test_first_turn_persona_ids_over_the_cap_rejected_before_any_db_work(session_factory):
    """A persona_ids list longer than
    MAX_CONVERSATION_PERSONAS is rejected with invalid_input BEFORE any
    validation/persistence work — same shape as the malformed-id and
    inaccessible-id rejections (no conversation, no persisted message)."""
    from backend.constants import MAX_CONVERSATION_PERSONAS

    user = await _make_user(session_factory)
    too_many = [str(uuid.uuid4()) for _ in range(MAX_CONVERSATION_PERSONAS + 1)]

    ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": too_many})

    assert conv_id is None
    assert ws.frames_of_type("error")[0]["code"] == "invalid_input"
    assert await _fetch_conversations(session_factory, user.id) == []


@pytest.mark.asyncio
async def test_first_turn_persona_ids_at_the_cap_is_not_rejected_by_the_cap_itself(
    session_factory,
):
    """Exactly MAX_CONVERSATION_PERSONAS ids is not rejected BY THE CAP — it
    still fails accessibility validation (these are random unknown ids), but
    with invalid_input from the accessibility check, not a length error;
    proves the cap is a strict '>', not '>='."""
    from backend.constants import MAX_CONVERSATION_PERSONAS

    user = await _make_user(session_factory)
    exactly_at_cap = [str(uuid.uuid4()) for _ in range(MAX_CONVERSATION_PERSONAS)]

    ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": exactly_at_cap})

    assert conv_id is None
    # Still invalid_input (unknown ids) — the point is this is the
    # AVAILABILITY message, reached only if the cap didn't fire.
    assert ws.frames_of_type("error")[0]["code"] == "invalid_input"
    assert (
        ws.frames_of_type("error")[0]["detail"]
        == "One of the selected personas is not available to you."
    )


@pytest.mark.asyncio
async def test_later_turn_persona_ids_is_ignored_not_validated_or_persisted(session_factory):
    """A persona_ids sent on a turn that ALREADY carries a conversation_id
    (i.e. not the first turn) is silently ignored — even a garbage/
    inaccessible value must not error the turn or mutate the selection."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)

    # First turn: select persona.
    _ws1, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(persona.id)]})
    assert conv_id is not None
    assert await _fetch_selected_persona_ids(session_factory, conv_id) == [persona.id]

    # Second turn: send a completely bogus persona_ids value. Must be
    # silently ignored — no error, selection unchanged.
    ws2 = await _run_second_turn(
        session_factory, user, conv_id, {"persona_ids": ["not-a-uuid-either"]}
    )

    assert ws2.frames_of_type("error") == []
    assert await _fetch_selected_persona_ids(session_factory, conv_id) == [persona.id]


# ---------------------------------------------------------------------------
# ConversationSummary/ConversationDetail persona chips.
# Drives the real service functions (they open their own session via the
# `session()` seam — see conftest's `_AppSessionFactory` fallback path, which
# resolves to a fresh session against the real test database when no
# transactional `db` fixture session is published, exactly what this file's
# committed-session harness needs to see the rows the turn above committed).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_conversation_summary_carries_persona_chips(session_factory):
    """list_conversations' ConversationSummary.personas reflects the
    selection made on the first turn — id/name/icon_url, in selection
    order."""
    from backend.services.conversations import list_conversations

    user = await _make_user(session_factory)
    persona_a = await _make_persona(session_factory, name="Sales Ops")
    persona_b = await _make_persona(session_factory, name="Finance")
    await _connect(session_factory, user.id, persona_a.id)
    await _connect(session_factory, user.id, persona_b.id)

    _ws, conv_id = await _run_first_turn(
        session_factory, user, {"persona_ids": [str(persona_a.id), str(persona_b.id)]}
    )
    assert conv_id is not None

    summaries = await list_conversations(user.id)
    assert len(summaries) == 1
    chips = summaries[0].personas
    assert [c.id for c in chips] == [persona_a.id, persona_b.id]
    assert [c.name for c in chips] == [persona_a.name, persona_b.name]


@pytest.mark.asyncio
async def test_conversation_summary_without_a_selection_has_no_chips(session_factory):
    """A conversation with no selection (e.g. an automation's delivery thread
    nobody could be pinned to) lists an empty personas list, not an
    error."""
    from backend.services.conversations import list_conversations

    user = await _make_user(session_factory)
    async with session_factory() as session:
        session.add(Conversation(user_id=user.id))
        await session.commit()

    summaries = await list_conversations(user.id)
    assert len(summaries) == 1
    assert summaries[0].personas == []


@pytest.mark.asyncio
async def test_conversation_detail_carries_persona_chips(session_factory):
    """get_conversation_detail's ConversationDetail (a ConversationSummary
    subclass) also carries the persona chips."""
    from backend.services.conversations import get_conversation_detail

    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)

    _ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(persona.id)]})
    assert conv_id is not None

    detail = await get_conversation_detail(user.id, conv_id)
    assert [c.id for c in detail.personas] == [persona.id]


@pytest.mark.asyncio
async def test_conversation_summary_persona_chip_available_flips_when_persona_disabled(
    session_factory,
):
    """`personas_by_conversation`'s `available`
    must go False for a selected persona once it is disabled
    (``personas.enabled``), and stay True beforehand — a mutation forcing `available=True`
    unconditionally once left the whole backend suite green."""
    from backend.services.conversations import list_conversations

    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory, name="Sales Ops")
    await _connect(session_factory, user.id, persona.id)

    _ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(persona.id)]})
    assert conv_id is not None

    summaries_before = await list_conversations(user.id)
    assert summaries_before[0].personas[0].available is True

    async with session_factory() as session:
        db_persona = await session.get(Persona, persona.id)
        db_persona.enabled = False
        await session.commit()

    summaries_after = await list_conversations(user.id)
    assert summaries_after[0].personas[0].available is False


@pytest.mark.asyncio
async def test_conversation_summary_persona_chip_available_flips_when_disconnected(
    session_factory,
):
    """A selected persona the user has since been disconnected
    from drops out of the conversation's routing set — its chip stays, but
    ``available`` goes False."""
    from backend.services.conversations import list_conversations

    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)

    _ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(persona.id)]})
    assert conv_id is not None
    assert (await list_conversations(user.id))[0].personas[0].available is True

    async with session_factory() as session:
        await session.execute(UserPersona.__table__.delete().where(UserPersona.user_id == user.id))
        await session.commit()

    chips = (await list_conversations(user.id))[0].personas
    assert [c.id for c in chips] == [persona.id]
    assert chips[0].available is False


async def _message_count(maker: async_sessionmaker, conversation_id: uuid.UUID) -> int:
    async with maker() as session:
        return (
            await session.execute(
                select(func.count())
                .select_from(Message)
                .where(Message.conversation_id == conversation_id)
            )
        ).scalar_one()


async def _later_turn(maker, user, conversation_id, run_impl):
    from backend.api import chat as chat_module

    ws = FakeWebSocket()
    supervisor_calls: list[dict] = []

    async def _spy(**kwargs):
        supervisor_calls.append(kwargs)
        return await run_impl(**kwargs)

    async with maker() as db:
        with _patched_supervisor(_spy):
            await chat_module._process_turn(
                ws, user, db, {"message": "again", "conversation_id": str(conversation_id)}
            )
    await _drain_background_tasks()
    return ws, supervisor_calls


@pytest.mark.asyncio
async def test_later_turn_after_every_persona_dropped_out_is_refused_before_persisting(
    session_factory,
):
    """Every selected persona has
    dropped out (disconnected) — the turn is refused with the "any more"
    copy BEFORE anything is stored (no user message, no error reply) and
    the Supervisor is never called."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)
    _ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(persona.id)]})
    assert conv_id is not None
    before = await _message_count(session_factory, conv_id)
    async with session_factory() as session:
        await session.execute(UserPersona.__table__.delete().where(UserPersona.user_id == user.id))
        await session.commit()

    ws, calls = await _later_turn(session_factory, user, conv_id, await _returns())

    errors = ws.frames_of_type("error")
    assert [e["code"] for e in errors] == ["persona_required"]
    assert errors[0]["detail"] == PERSONA_REQUIRED_DROPPED_OUT_DETAIL
    assert calls == []
    assert await _message_count(session_factory, conv_id) == before


@pytest.mark.asyncio
async def test_later_turn_in_a_conversation_that_never_had_a_persona_is_refused(
    session_factory,
):
    """A conversation with no selection at all (an automation's delivery
    thread nobody could be pinned to) gets the "no persona" copy — never
    "any more" — and nothing is stored."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)
    async with session_factory() as session:
        conversation = Conversation(user_id=user.id)
        session.add(conversation)
        await session.commit()
        conv_id = conversation.id

    ws, calls = await _later_turn(session_factory, user, conv_id, await _returns())

    errors = ws.frames_of_type("error")
    assert [e["code"] for e in errors] == ["persona_required"]
    assert errors[0]["detail"] == PERSONA_REQUIRED_NEVER_SELECTED_DETAIL
    assert "any more" not in errors[0]["detail"]
    assert calls == []
    assert await _message_count(session_factory, conv_id) == 0


@pytest.mark.asyncio
async def test_supervisor_backstop_maps_to_persona_required(session_factory):
    """Backstop: a selection that drops out between the pre-persist check
    and routing surfaces ``PersonaSelectionRequiredError`` from
    ``Supervisor.run`` — still a clean ``persona_required``, with the copy
    matching ``had_selection``."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)
    _ws, conv_id = await _run_first_turn(session_factory, user, {"persona_ids": [str(persona.id)]})

    async def _raise(**_kwargs):
        raise PersonaSelectionRequiredError("dropped mid-turn", had_selection=True)

    ws, _calls = await _later_turn(session_factory, user, conv_id, _raise)

    errors = ws.frames_of_type("error")
    assert [e["code"] for e in errors] == ["persona_required"]
    assert errors[0]["detail"] == PERSONA_REQUIRED_DROPPED_OUT_DETAIL


@pytest.mark.asyncio
async def test_first_turn_with_inline_attachments_is_refused_before_a_conversation_exists(
    session_factory,
):
    """The retired inline `attachments` field is refused before the
    conversation is created -- the only frame is the `invalid_input` error, no
    conversation row, no attachment row, no Supervisor call."""
    from backend.api import chat as chat_module
    from backend.constants import INLINE_ATTACHMENTS_RETIRED_DETAIL
    from backend.db.models.conversations import MessageAttachment

    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)

    ws = FakeWebSocket()
    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(return_value=SupervisorResult(response="ok"))
    async with session_factory() as db:
        with patch("backend.api.chat.Supervisor", MagicMock(return_value=mock_sup)):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {
                    "message": "hello",
                    "persona_ids": [str(persona.id)],
                    "attachments": [{"media_type": "image/png", "data": "aGk="}],
                },
            )
    await _drain_background_tasks()

    assert [(f["type"], f.get("code"), f.get("detail")) for f in ws.sent] == [
        ("error", "invalid_input", INLINE_ATTACHMENTS_RETIRED_DETAIL)
    ]
    assert await _fetch_conversations(session_factory, user.id) == []
    mock_sup.run.assert_not_called()
    async with session_factory() as s:
        count = (
            await s.execute(
                select(func.count())
                .select_from(MessageAttachment)
                .where(MessageAttachment.user_id == user.id)
            )
        ).scalar_one()
    assert count == 0
