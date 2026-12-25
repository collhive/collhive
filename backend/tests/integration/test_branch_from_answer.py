"""Integration tests — "Branch" under an answer: a new conversation with every
message up to and including that answer, same owner, same persona selection,
copied attachments, a "(branch)" title and a breadcrumb to its source.

The harness mirrors test_branch_from_run.py (a per-test rolled-back transaction
the app's own sessions join).
"""

import os
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.constants import MAX_CONVERSATION_TITLE_LENGTH
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    StorageBackend,
)
from backend.db.models.conversations import (
    Conversation,
    ConversationDraft,
    ConversationPersona,
    Message,
    MessageAttachment,
)
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.session import get_db
from backend.main import create_app
from backend.services._conversations_crypto import (
    decrypt_attachment_data,
    decrypt_message_content,
    encrypt_attachment_data,
    encrypt_message_content,
)
from backend.services._conversations_persistence import (
    collect_attachment_blob_refs,
    copy_messages_into,
    create_conversation,
    delete_attachment_blobs,
    persist_assistant_message,
    persist_message_attachments,
    persist_user_message,
)
from backend.storage import get_blob_store_for_backend
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


async def _make_user(db: AsyncSession) -> User:
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


def _app(user: User, db: AsyncSession):
    app = create_app()

    async def override_user():
        return make_actor(user)

    async def override_db():
        yield db

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_db
    return app


async def _post(user: User, db: AsyncSession, conv_id, message_id):
    async with AsyncClient(transport=ASGITransport(app=_app(user, db)), base_url="http://t") as c:
        return await c.post(
            f"/api/conversations/{conv_id}/branch", json={"message_id": str(message_id)}
        )


async def _get(user: User, db: AsyncSession, path: str):
    async with AsyncClient(transport=ASGITransport(app=_app(user, db)), base_url="http://t") as c:
        return await c.get(path)


async def _persona(db: AsyncSession, name: str) -> Persona:
    persona = Persona(name=f"{name} {uuid.uuid4().hex[:8]}")
    db.add(persona)
    await db.flush()
    return persona


async def _seed_thread(db: AsyncSession, user: User, title="Quarterly plan"):
    """u1, a1, u2, a2, u3, a3 in one conversation with two personas selected."""
    conv = await create_conversation(db, user.id, title=title)
    p1, p2 = await _persona(db, "Alpha"), await _persona(db, "Beta")
    db.add(ConversationPersona(conversation_id=conv.id, persona_id=p2.id, position=0))
    db.add(ConversationPersona(conversation_id=conv.id, persona_id=p1.id, position=1))
    msgs = []
    for n in (1, 2, 3):
        msgs.append(await persist_user_message(db, conv, f"question {n}"))
        msgs.append(await persist_assistant_message(db, conv, f"**answer** {n}"))
    await db.commit()
    return conv, msgs, (p2, p1)


async def _rows(db: AsyncSession, conv_id) -> list[Message]:
    return list(
        (
            await db.execute(
                select(Message).where(Message.conversation_id == conv_id).order_by(Message.sequence)
            )
        )
        .scalars()
        .all()
    )


async def _text(db: AsyncSession, user: User, msg: Message) -> str:
    return await decrypt_message_content(db, msg.content, user.id)


@pytest.mark.asyncio
async def test_branch_copies_history_up_to_the_answer_personas_title_and_breadcrumb(db):
    user = await _make_user(db)
    conv, msgs, (p_first, p_second) = await _seed_thread(db, user)
    answer_2 = msgs[3]

    resp = await _post(user, db, conv.id, answer_2.id)
    assert resp.status_code == 201, resp.text
    new_id = uuid.UUID(resp.json()["conversation_id"])
    assert resp.json()["title"] == "Quarterly plan (branch)"

    copied = await _rows(db, new_id)
    assert [m.sequence for m in copied] == [1, 2, 3, 4]
    assert [m.role for m in copied] == ["user", "assistant", "user", "assistant"]
    assert [await _text(db, user, m) for m in copied] == [
        "question 1", "**answer** 1", "question 2", "**answer** 2",
    ]  # fmt: skip
    assert all(m.audit_event_id is None and m.automation_run_id is None for m in copied)
    assert [m.created_at for m in copied] == [m.created_at for m in msgs[:4]]

    # Persona selection: same personas, same order.
    sel = (
        (
            await db.execute(
                select(ConversationPersona)
                .where(ConversationPersona.conversation_id == new_id)
                .order_by(ConversationPersona.position)
            )
        )
        .scalars()
        .all()
    )
    assert [s.persona_id for s in sel] == [p_first.id, p_second.id]

    # Breadcrumb on the detail and on the list; source title is read live.
    detail = (await _get(user, db, f"/api/conversations/{new_id}")).json()
    assert detail["title"] == "Quarterly plan (branch)"
    assert detail["branched_from_conversation_id"] == str(conv.id)
    assert detail["branched_from_conversation_title"] == "Quarterly plan"
    assert detail["message_count"] == 4
    listed = {
        c["id"]: c for c in (await _get(user, db, "/api/conversations")).json()
    }  # fmt: skip
    assert listed[str(new_id)]["branched_from_conversation_title"] == "Quarterly plan"
    assert listed[str(conv.id)]["branched_from_conversation_id"] is None

    # A rename of the source shows in the breadcrumb.
    source = await db.get(Conversation, conv.id)
    source.title = await encrypt_message_content(db, "Renamed", user.id)
    await db.flush()
    detail = (await _get(user, db, f"/api/conversations/{new_id}")).json()
    assert detail["branched_from_conversation_title"] == "Renamed"
    assert detail["title"] == "Quarterly plan (branch)"

    # The original is untouched: all six messages, nothing marked.
    original = (await _get(user, db, f"/api/conversations/{conv.id}")).json()
    assert len(original["messages"]) == 6
    assert original["title"] == "Renamed"
    assert original["branched_from_conversation_id"] is None


@pytest.mark.asyncio
async def test_branch_does_not_carry_secrets_draft_suggestions_or_turn_state(db):
    user = await _make_user(db)
    conv, msgs, _ = await _seed_thread(db, user)
    answer = msgs[1]
    answer.secret_items = b"sealed-secret"
    answer.secret_items_expires_at = datetime.now(UTC)
    answer.suggested_prompt = await encrypt_message_content(db, "next?", user.id)
    answer.cut_off = True
    answer.cut_off_reason = "length"
    answer.tool_results_compacted = True
    answer.user_choices = await encrypt_message_content(db, "[]", user.id)
    msgs[0].turn_status = "ended"
    db.add(
        ConversationDraft(
            conversation_id=conv.id,
            user_id=user.id,
            content=await encrypt_message_content(db, "half-typed", user.id),
        )
    )
    conv.pending_clarification = {"original_message": "x", "question": "y"}
    conv.pinned = True
    await db.commit()

    resp = await _post(user, db, conv.id, answer.id)
    assert resp.status_code == 201, resp.text
    new_id = uuid.UUID(resp.json()["conversation_id"])
    first, second = await _rows(db, new_id)
    assert second.secret_items is None and second.secret_items_expires_at is None
    assert second.suggested_prompt is None and second.resume_state is None
    assert second.cut_off is True and second.cut_off_reason == "length"
    assert second.tool_results_compacted is True
    assert second.user_choices is not None
    assert first.turn_status is None
    new_conv = await db.get(Conversation, new_id)
    assert new_conv.pending_clarification is None and new_conv.pinned is False
    assert await db.get(ConversationDraft, new_id) is None
    # Opened at that answer: no unseen-answer dot.
    assert new_conv.last_seen_message_id == second.id
    assert new_conv.user_id == user.id


@pytest.mark.asyncio
async def test_branch_copies_attachments_and_either_conversation_can_go(db):
    user = await _make_user(db)
    conv, msgs, _ = await _seed_thread(db, user)
    await persist_message_attachments(db, msgs[0], [(b"user-png", "image/png")], user.id)
    await persist_message_attachments(db, msgs[1], [(b"answer-png", "image/png")], user.id)
    await persist_message_attachments(db, msgs[4], [(b"later-png", "image/png")], user.id)

    resp = await _post(user, db, conv.id, msgs[1].id)
    assert resp.status_code == 201, resp.text
    new_id = uuid.UUID(resp.json()["conversation_id"])
    copied = await _rows(db, new_id)
    new_atts = (
        (
            await db.execute(
                select(MessageAttachment).where(
                    MessageAttachment.message_id.in_([m.id for m in copied])
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(new_atts) == 2  # not the one after the branch point
    src_atts = (
        (
            await db.execute(
                select(MessageAttachment).where(
                    MessageAttachment.message_id.in_([msgs[0].id, msgs[1].id])
                )
            )
        )
        .scalars()
        .all()
    )
    assert {a.id for a in new_atts}.isdisjoint({a.id for a in src_atts})

    def cipher(att):
        if att.storage_backend == StorageBackend.POSTGRES.value:
            return att.data
        return get_blob_store_for_backend(StorageBackend(att.storage_backend)).get(att.object_key)

    assert sorted([await decrypt_attachment_data(db, cipher(a), user.id) for a in new_atts]) == [
        b"answer-png",
        b"user-png",
    ]
    keys = {a.object_key for a in src_atts} & {a.object_key for a in new_atts}
    assert keys <= {None}  # a stored file is never shared

    # Delete the branch the way the app does (rows, then its blob files): the
    # source's attachments and files are intact.
    refs = await collect_attachment_blob_refs(db, [new_id])
    delete_attachment_blobs(refs)
    await db.delete(await db.get(Conversation, new_id))
    await db.flush()
    for a in src_atts:
        assert await db.get(MessageAttachment, a.id) is not None
        assert (await decrypt_attachment_data(db, cipher(a), user.id)) in (
            b"user-png",
            b"answer-png",
        )
    for a in new_atts:
        # The deleted branch's own files are gone with it or at least not the source's.
        assert a.id not in {s.id for s in src_atts}

    # And the other way round: branch again, delete the source, the branch keeps working.
    resp = await _post(user, db, conv.id, msgs[1].id)
    again_id = uuid.UUID(resp.json()["conversation_id"])
    again = await _rows(db, again_id)
    again_atts = (
        (
            await db.execute(
                select(MessageAttachment).where(
                    MessageAttachment.message_id.in_([m.id for m in again])
                )
            )
        )
        .scalars()
        .all()
    )
    await db.delete(await db.get(Conversation, conv.id))
    await db.flush()
    assert len(again_atts) == 2
    for a in again_atts:
        assert await db.get(MessageAttachment, a.id) is not None
        assert (await decrypt_attachment_data(db, cipher(a), user.id)) in (
            b"user-png",
            b"answer-png",
        )
    # The breadcrumb goes with the source; the branch stays whole.
    detail = (await _get(user, db, f"/api/conversations/{again_id}")).json()
    assert detail["branched_from_conversation_id"] is None
    assert detail["branched_from_conversation_title"] is None
    assert len(detail["messages"]) == 2


async def _set_summary(db, user, conv, *, through: int, marker: int | None):
    conv.rolling_summary = await encrypt_message_content(db, "the summary", user.id)
    conv.summary_through_sequence = through
    conv.summary_marker_sequence = marker
    conv.summary_updated_at = datetime.now(UTC)
    await db.commit()


@pytest.mark.asyncio
async def test_branch_keeps_a_summary_that_covers_nothing_past_the_answer(db):
    user = await _make_user(db)
    conv, msgs, _ = await _seed_thread(db, user)
    await _set_summary(db, user, conv, through=2, marker=3)

    resp = await _post(user, db, conv.id, msgs[3].id)  # answer 2, sequence 4
    new_conv = await db.get(Conversation, uuid.UUID(resp.json()["conversation_id"]))
    assert new_conv.rolling_summary == conv.rolling_summary
    assert (new_conv.summary_through_sequence, new_conv.summary_marker_sequence) == (2, 3)
    assert new_conv.summary_updated_at == conv.summary_updated_at


@pytest.mark.asyncio
async def test_branch_drops_a_summary_that_covers_messages_past_the_answer(db):
    user = await _make_user(db)
    conv, msgs, _ = await _seed_thread(db, user)
    await _set_summary(db, user, conv, through=5, marker=3)

    resp = await _post(user, db, conv.id, msgs[3].id)  # answer 2, sequence 4: through 5 > 4
    new_conv = await db.get(Conversation, uuid.UUID(resp.json()["conversation_id"]))
    assert new_conv.rolling_summary is None
    assert new_conv.summary_through_sequence is None
    assert new_conv.summary_marker_sequence is None
    assert new_conv.summary_updated_at is None

    # Covered messages but the "summarised" line sits past the answer: dropped too.
    await _set_summary(db, user, conv, through=2, marker=5)
    resp = await _post(user, db, conv.id, msgs[3].id)
    assert (
        await db.get(Conversation, uuid.UUID(resp.json()["conversation_id"]))
    ).rolling_summary is None


@pytest.mark.asyncio
async def test_branch_titles_untitled_and_long_sources(db):
    user = await _make_user(db)
    conv, msgs, _ = await _seed_thread(db, user)
    conv.title = None
    await db.commit()
    resp = await _post(user, db, conv.id, msgs[1].id)
    assert resp.json()["title"] == "Conversation (branch)"
    detail = (await _get(user, db, f"/api/conversations/{resp.json()['conversation_id']}")).json()
    assert detail["branched_from_conversation_title"] is None
    assert detail["branched_from_conversation_id"] == str(conv.id)

    conv.title = await encrypt_message_content(db, "x" * MAX_CONVERSATION_TITLE_LENGTH, user.id)
    await db.commit()
    resp = await _post(user, db, conv.id, msgs[1].id)
    title = resp.json()["title"]
    assert len(title) == MAX_CONVERSATION_TITLE_LENGTH and title.endswith(" (branch)")


@pytest.mark.asyncio
async def test_branch_refuses_what_is_not_a_finished_answer(db):
    user = await _make_user(db)
    conv, msgs, _ = await _seed_thread(db, user)

    resp = await _post(user, db, conv.id, msgs[2].id)  # a user message
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "not_an_answer"

    for status_value, code in (
        ("error", "answer_failed"),
        ("rbac_denied", "answer_failed"),
        ("clarification_requested", "not_an_answer"),
    ):
        audit = AuditEvent(
            id=uuid.uuid4(), user_id=user.id, user_role="user", status=status_value,
            conversation_id=conv.id, response_summary="x", latency_ms=1,
        )  # fmt: skip
        db.add(audit)
        await db.flush()
        msgs[3].audit_event_id = audit.id
        await db.flush()
        resp = await _post(user, db, conv.id, msgs[3].id)
        assert resp.status_code == 409 and resp.json()["detail"]["code"] == code, status_value
    msgs[3].audit_event_id = None

    for turn_status in ("queued", "running", "paused"):
        msgs[2].turn_status = turn_status  # the prompt this answer belongs to
        await db.flush()
        resp = await _post(user, db, conv.id, msgs[3].id)
        assert resp.status_code == 409 and resp.json()["detail"]["code"] == "answer_not_finished"
    msgs[2].turn_status = "ended"
    await db.flush()
    assert (await _post(user, db, conv.id, msgs[3].id)).status_code == 201

    # Nothing was created by the refusals: the source plus the one branch.
    assert len((await _get(user, db, "/api/conversations")).json()) == 2


@pytest.mark.asyncio
async def test_branch_is_a_404_for_other_users_unknown_and_foreign_messages(db):
    owner = await _make_user(db)
    intruder = await _make_user(db)
    conv, msgs, _ = await _seed_thread(db, owner)
    other_conv, other_msgs, _ = await _seed_thread(db, owner, title="Other")

    resp = await _post(intruder, db, conv.id, msgs[1].id)
    assert resp.status_code == 404
    stranger = await _post(intruder, db, uuid.uuid4(), msgs[1].id)
    assert stranger.status_code == 404
    assert resp.json()["detail"] == stranger.json()["detail"]  # no existence leak

    assert (await _post(owner, db, conv.id, uuid.uuid4())).status_code == 404
    # A message of ANOTHER conversation of the owner is not in this one.
    assert (await _post(owner, db, conv.id, other_msgs[1].id)).status_code == 404
    assert (
        await db.execute(select(Conversation).where(Conversation.user_id == intruder.id))
    ).first() is None


async def _audit(db, user, conv, status_value):
    audit = AuditEvent(
        id=uuid.uuid4(), user_id=user.id, user_role="user", status=status_value,
        conversation_id=conv.id, response_summary="x", latency_ms=1,
    )  # fmt: skip
    db.add(audit)
    await db.flush()
    return audit.id


@pytest.mark.asyncio
async def test_a_copied_failed_reply_stays_a_failed_reply_and_cannot_be_branched(db):
    user = await _make_user(db)
    conv = await create_conversation(db, user.id, title="Retried")
    await persist_user_message(db, conv, "q1")
    failed = await persist_assistant_message(
        db, conv, "boom", audit_event_id=await _audit(db, user, conv, "error")
    )
    good = await persist_assistant_message(db, conv, "the real answer")
    await db.commit()

    resp = await _post(user, db, conv.id, good.id)
    assert resp.status_code == 201, resp.text
    first_id = uuid.UUID(resp.json()["conversation_id"])
    detail = (await _get(user, db, f"/api/conversations/{first_id}")).json()
    by_content = {m["content"]: m for m in detail["messages"]}
    assert by_content["boom"]["is_error"] is True
    assert by_content["the real answer"]["is_error"] is False
    copied_failed = (await _rows(db, first_id))[1]
    assert copied_failed.copied_answer_status == "error" and copied_failed.audit_event_id is None
    assert failed.copied_answer_status is None  # the source row is untouched

    # The copied failure is refused like the original.
    refused = await _post(user, db, first_id, copied_failed.id)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "answer_failed"

    # A branch of a branch keeps it.
    third = (await _rows(db, first_id))[2]
    resp = await _post(user, db, first_id, third.id)
    assert resp.status_code == 201, resp.text
    again = await _rows(db, uuid.UUID(resp.json()["conversation_id"]))
    assert again[1].copied_answer_status == "error"
    assert resp.json()["title"] == "Retried (branch)"  # one suffix, not two


@pytest.mark.asyncio
async def test_a_copied_clarification_stays_a_clarification(db):
    user = await _make_user(db)
    conv = await create_conversation(db, user.id, title="Vague")
    await persist_user_message(db, conv, "do it")
    ask = await persist_assistant_message(
        db,
        conv,
        "Which one?",
        audit_event_id=await _audit(db, user, conv, "clarification_requested"),
    )
    await persist_user_message(db, conv, "the first")
    good = await persist_assistant_message(db, conv, "done")
    await db.commit()

    resp = await _post(user, db, conv.id, good.id)
    new_id = uuid.UUID(resp.json()["conversation_id"])
    detail = (await _get(user, db, f"/api/conversations/{new_id}")).json()
    assert [m["is_clarification"] for m in detail["messages"]] == [False, True, False, False]
    copied_ask = (await _rows(db, new_id))[1]
    refused = await _post(user, db, new_id, copied_ask.id)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "not_an_answer"
    assert ask.id != copied_ask.id


@pytest.mark.asyncio
async def test_copy_messages_into_copies_a_legacy_postgres_attachment_row(db):
    user = await _make_user(db)
    conv, msgs, _ = await _seed_thread(db, user)
    cipher = await encrypt_attachment_data(db, b"legacy-bytes", user.id)
    legacy = MessageAttachment(
        message_id=msgs[0].id,
        media_type="image/png",
        data=cipher,
        storage_backend=StorageBackend.POSTGRES.value,
        object_key=None,
        byte_size=12,
    )
    db.add(legacy)
    await db.flush()

    new_conv = Conversation(user_id=user.id)
    db.add(new_conv)
    await db.flush()
    copies = await copy_messages_into(db, new_conv, msgs[:2], user.id)

    copied = (
        await db.execute(
            select(MessageAttachment).where(MessageAttachment.message_id == copies[msgs[0].id].id)
        )
    ).scalar_one()
    assert copied.id != legacy.id
    assert copied.storage_backend == StorageBackend.POSTGRES.value
    assert copied.object_key is None
    assert await decrypt_attachment_data(db, copied.data, user.id) == b"legacy-bytes"
    await db.delete(await db.get(MessageAttachment, legacy.id))
    await db.flush()
    assert await db.get(MessageAttachment, copied.id) is not None


async def _answer_by_persona(db, user, conv, persona, text):
    audit_id = await _audit(db, user, conv, "success")
    db.add(
        AgentTraceEvent(
            audit_event_id=audit_id,
            sequence=1,
            event_type="group_routed",
            actor="supervisor",
            payload={
                "persona_id": str(persona.id),
                "persona_name": persona.name,
                "persona_icon_url": persona.icon_url,
                "reason": "single_persona",
            },
        )
    )
    await db.flush()
    return await persist_assistant_message(db, conv, text, audit_event_id=audit_id)


@pytest.mark.asyncio
async def test_copied_answers_keep_their_persona_badge_through_branches_of_branches(db):
    user = await _make_user(db)
    conv = await create_conversation(db, user.id, title="Badges")
    persona = await _persona(db, "Finance")
    persona.icon_url = "https://example.test/f.png"
    await persist_user_message(db, conv, "q1")
    a1 = await _answer_by_persona(db, user, conv, persona, "a1")
    await persist_user_message(db, conv, "q2")
    await db.commit()

    resp = await _post(user, db, conv.id, a1.id)
    first = uuid.UUID(resp.json()["conversation_id"])
    msgs = (await _get(user, db, f"/api/conversations/{first}")).json()["messages"]
    assert msgs[0]["persona"] is None
    assert msgs[1]["persona"] == {
        "id": str(persona.id),
        "name": persona.name,
        "icon_url": "https://example.test/f.png",
    }
    assert msgs[1]["trace_events"] == []  # the badge does not come from a trace

    # A branch of the branch keeps it, and reads the persona's CURRENT name.
    persona.name = f"Renamed {uuid.uuid4().hex[:6]}"
    await db.flush()
    copied_a1 = (await _rows(db, first))[1]
    resp = await _post(user, db, first, copied_a1.id)
    second = uuid.UUID(resp.json()["conversation_id"])
    msgs = (await _get(user, db, f"/api/conversations/{second}")).json()["messages"]
    assert msgs[1]["persona"]["id"] == str(persona.id)
    assert msgs[1]["persona"]["name"] == persona.name

    # Delete the persona: no badge, the messages stay.
    await db.delete(persona)
    await db.flush()
    msgs = (await _get(user, db, f"/api/conversations/{second}")).json()["messages"]
    assert len(msgs) == 2 and msgs[1]["persona"] is None


@pytest.mark.asyncio
async def test_a_persona_already_gone_is_not_copied(db):
    user = await _make_user(db)
    conv = await create_conversation(db, user.id, title="Gone")
    persona = await _persona(db, "Short lived")
    await persist_user_message(db, conv, "q")
    a = await _answer_by_persona(db, user, conv, persona, "a")
    await db.delete(persona)
    await db.commit()

    resp = await _post(user, db, conv.id, a.id)
    assert resp.status_code == 201, resp.text
    copied = (await _rows(db, uuid.UUID(resp.json()["conversation_id"])))[1]
    assert copied.copied_persona_id is None


@pytest.mark.asyncio
async def test_a_branch_keeps_which_bubble_of_a_chained_turn_each_answer_is(db):
    user = await _make_user(db)
    conv = await create_conversation(db, user.id, title="Chained")
    alpha, beta = await _persona(db, "Alpha"), await _persona(db, "Beta")
    await persist_user_message(db, conv, "plan it and cost it")
    await persist_assistant_message(db, conv, "the plan", chain_persona_id=alpha.id)
    second = await persist_assistant_message(
        db, conv, "the costs", chain_step=1, chain_persona_id=beta.id
    )
    await persist_user_message(db, conv, "thanks")
    await db.commit()

    resp = await _post(user, db, conv.id, second.id)
    branch = uuid.UUID(resp.json()["conversation_id"])
    rows = await _rows(db, branch)
    assert [(m.role, m.chain_step) for m in rows] == [
        ("user", None),
        ("assistant", None),
        ("assistant", 1),
    ]
    msgs = (await _get(user, db, f"/api/conversations/{branch}")).json()["messages"]
    assert [m["chain_step"] for m in msgs] == [None, None, 1]
    assert [(m["persona"] or {}).get("name") for m in msgs[1:]] == [alpha.name, beta.name]
