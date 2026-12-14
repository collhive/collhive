"""Characterization tests for ``branch_conversation_from_run``.

At 113 lines this is the largest function in the conversation domain, and it
had **no** test. It is also the one whose invariants are easiest to break
silently during the no-own-session refactor, because it deliberately does several things that
look like mistakes until you know why:

- it copies **ciphertext verbatim** instead of decrypting and re-encrypting
- it clears ``automation_run_id`` and ``audit_event_id`` on the copies
- it **duplicates** attachment rows rather than sharing them
- it preserves the source ``created_at`` but renumbers ``sequence`` from 1

Each of those is load-bearing and each would survive a careless refactor
looking fine. These tests pin them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import AutomationRunStatus, AutomationTrigger
from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
from backend.db.models.conversations import Conversation, Message, MessageAttachment
from backend.db.models.identity import User
from backend.services._conversations_crypto import (
    decrypt_attachment_data,
    decrypt_message_content,
    encrypt_attachment_data,
    encrypt_message_content,
)
from backend.services._conversations_persistence import branch_conversation_from_run
from backend.tests.integration.conftest import ASYNC_URL, _current_test_session

pytestmark = pytest.mark.default_own_automation_persona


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


async def _make_automation(db: AsyncSession, user: User) -> Automation:
    """A real automations row — `branched_from_automation_id` is an actual FK,
    so a made-up UUID fails the constraint rather than the assertion."""
    auto = Automation(user_id=user.id, display_name="Src Automation")
    db.add(auto)
    await db.flush()
    return auto


async def _make_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"u-{uid}@test.local",
        display_name="Branch User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_run(
    db: AsyncSession,
    user: User,
    *,
    texts: list[tuple[str, str]],
    run_id: uuid.UUID,
    attach_to_first: bytes | None = None,
    created_at: datetime | None = None,
) -> tuple[Conversation, list[Message]]:
    """A source conversation holding one tagged automation run.

    Migration 0092: ``messages.automation_run_id``
    is now a real FK to ``automation_runs.id`` — this seeds a real, minimal
    blueprint -> instance -> run chain using the CALLER-SUPPLIED *run_id* as
    the ``automation_runs.id`` primary key, so every existing call site
    (which generates its own ``run_id`` up front, tags messages with it, and
    later passes the SAME value to ``branch_conversation_from_run``) keeps
    working unchanged.
    """
    conv = Conversation(user_id=user.id, message_count=len(texts))
    db.add(conv)
    await db.flush()

    automation = Automation(user_id=user.id, display_name="Run source automation")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(blueprint_id=automation.id, user_id=user.id)
    db.add(instance)
    await db.flush()
    db.add(
        AutomationRun(
            id=run_id,
            instance_id=instance.id,
            trigger=AutomationTrigger.SCHEDULED,
            status=AutomationRunStatus.SUCCESS,
        )
    )
    await db.flush()

    msgs = []
    for i, (role, body) in enumerate(texts, start=1):
        m = Message(
            conversation_id=conv.id,
            sequence=i,
            role=role,
            content=await encrypt_message_content(db, body, user.id),
            automation_run_id=run_id,
            audit_event_id=uuid.uuid4(),
            **({"created_at": created_at} if created_at is not None else {}),
        )
        db.add(m)
        await db.flush()
        msgs.append(m)

    if attach_to_first is not None:
        db.add(
            MessageAttachment(
                message_id=msgs[0].id,
                media_type="image/png",
                data=await encrypt_attachment_data(db, attach_to_first, user.id),
                byte_size=len(attach_to_first),
                filename="shot.png",
            )
        )
        await db.flush()
    return conv, msgs


# ---------------------------------------------------------------------------
# The unknown-run contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_returns_none_when_the_run_has_no_messages(db):
    """None is the caller's signal to 404 — not an empty conversation.

    Creating an empty conversation here would leave the user with a phantom
    thread they never asked for.
    """
    user = await _make_user(db)
    conv, _ = await _make_run(db, user, texts=[("user", "hi")], run_id=uuid.uuid4())

    result = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=uuid.uuid4(),  # a run that isn't there
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=None,
    )
    assert result is None

    count = (
        (await db.execute(select(Conversation).where(Conversation.user_id == user.id)))
        .scalars()
        .all()
    )
    assert len(count) == 1, "no conversation may be created for an unknown run"


# ---------------------------------------------------------------------------
# What gets copied
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_copies_only_the_named_run_not_the_whole_conversation(db):
    """A source conversation can hold several runs. Only the requested one moves."""
    user = await _make_user(db)
    wanted = uuid.uuid4()
    conv, _ = await _make_run(
        db, user, texts=[("user", "wanted-1"), ("assistant", "wanted-2")], run_id=wanted
    )
    # a second run in the same conversation — needs its own real
    # automation_runs row too (migration 0092's FK).
    other_automation = Automation(user_id=user.id, display_name="Other run source")
    db.add(other_automation)
    await db.flush()
    other_instance = AutomationInstance(blueprint_id=other_automation.id, user_id=user.id)
    db.add(other_instance)
    await db.flush()
    other_run = AutomationRun(
        instance_id=other_instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=AutomationRunStatus.SUCCESS,
    )
    db.add(other_run)
    await db.flush()
    other = other_run.id
    db.add(
        Message(
            conversation_id=conv.id,
            sequence=99,
            role="user",
            content=await encrypt_message_content(db, "other-run", user.id),
            automation_run_id=other,
        )
    )
    await db.flush()

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=wanted,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=None,
    )
    assert new_conv is not None

    copied = (
        (
            await db.execute(
                select(Message)
                .where(Message.conversation_id == new_conv.id)
                .order_by(Message.sequence)
            )
        )
        .scalars()
        .all()
    )
    bodies = [await decrypt_message_content(db, m.content, user.id) for m in copied]
    assert bodies == ["wanted-1", "wanted-2"]


@pytest.mark.asyncio
async def test_copied_messages_are_renumbered_from_one(db):
    """Sequence restarts at 1 — the copy is an ordinary conversation, not a
    continuation of the source's numbering."""
    user = await _make_user(db)
    run = uuid.uuid4()
    conv, _ = await _make_run(
        db, user, texts=[("user", "a"), ("assistant", "b"), ("user", "c")], run_id=run
    )
    # push the source sequences away from 1..n
    await db.execute(
        text("UPDATE messages SET sequence = sequence + 50 WHERE conversation_id = :c"),
        {"c": conv.id},
    )

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=None,
    )
    seqs = [
        m.sequence
        for m in (
            await db.execute(
                select(Message)
                .where(Message.conversation_id == new_conv.id)
                .order_by(Message.sequence)
            )
        )
        .scalars()
        .all()
    ]
    assert seqs == [1, 2, 3]


@pytest.mark.asyncio
async def test_copies_preserve_the_original_timestamps(db):
    """created_at is carried over deliberately: the branch shows when the
    automation actually ran, not when the user pressed Branch."""
    user = await _make_user(db)
    run = uuid.uuid4()
    original = datetime(2020, 1, 1, tzinfo=UTC)
    conv, _ = await _make_run(db, user, texts=[("user", "a")], run_id=run, created_at=original)

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=None,
    )
    copied = (
        await db.execute(select(Message).where(Message.conversation_id == new_conv.id))
    ).scalar_one()
    assert copied.created_at == original


# ---------------------------------------------------------------------------
# The decoupling invariants — each looks like an omission until you know why
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_copies_are_untagged_so_history_uses_the_normal_window(db):
    """automation_run_id must be cleared.

    If it survived, `load_history_for_llm` would apply the run-boundary rule
    instead of the ordinary last-20 window — the branched thread would silently
    lose its own history the moment it grew.
    """
    user = await _make_user(db)
    run = uuid.uuid4()
    conv, _ = await _make_run(db, user, texts=[("user", "a")], run_id=run)

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=None,
    )
    copied = (
        await db.execute(select(Message).where(Message.conversation_id == new_conv.id))
    ).scalar_one()
    assert copied.automation_run_id is None


@pytest.mark.asyncio
async def test_copies_do_not_inherit_the_source_audit_event_id(db):
    """This is a CONVERSATION copy, not an AUDIT copy.

    The run's audit_tool_calls / trace rows stay attached to the original run.
    Carrying audit_event_id across would make one tool call appear to belong to
    two conversations — corrupting the audit trail rather than extending it.
    """
    user = await _make_user(db)
    run = uuid.uuid4()
    conv, src = await _make_run(db, user, texts=[("user", "a")], run_id=run)
    assert src[0].audit_event_id is not None  # the source really has one

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=None,
    )
    copied = (
        await db.execute(select(Message).where(Message.conversation_id == new_conv.id))
    ).scalar_one()
    assert copied.audit_event_id is None


# ---------------------------------------------------------------------------
# Encryption: ciphertext is copied, never round-tripped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_message_ciphertext_is_copied_byte_for_byte(db):
    """Same owner → same DEK → the existing ciphertext is already valid.

    Decrypting to re-encrypt would mean handling one user's plaintext for no
    reason. Pinning the bytes means a refactor that "helpfully" round-trips
    through pgcrypto fails here rather than in production.
    """
    user = await _make_user(db)
    run = uuid.uuid4()
    conv, src = await _make_run(db, user, texts=[("user", "secret body")], run_id=run)

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=None,
    )
    copied = (
        await db.execute(select(Message).where(Message.conversation_id == new_conv.id))
    ).scalar_one()

    assert bytes(copied.content) == bytes(src[0].content), "ciphertext must be verbatim"
    assert await decrypt_message_content(db, copied.content, user.id) == "secret body"


@pytest.mark.asyncio
async def test_the_new_title_is_encrypted_under_the_owner_dek(db):
    """The title is the one field genuinely new here, so it IS encrypted —
    unlike the copied bodies."""
    user = await _make_user(db)
    run = uuid.uuid4()
    conv, _ = await _make_run(db, user, texts=[("user", "a")], run_id=run)

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run,
        user_id=user.id,
        title="A Branched Thread",
        branched_from_automation_id=None,
    )
    assert new_conv.title is not None
    assert bytes(new_conv.title) != b"A Branched Thread"  # not stored in the clear
    assert await decrypt_message_content(db, new_conv.title, user.id) == "A Branched Thread"


# ---------------------------------------------------------------------------
# Attachments are duplicated, not shared
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attachments_are_duplicated_as_new_rows(db):
    """New rows, copied ciphertext — NOT a second reference to the same row.

    message_attachments.message_id is ON DELETE CASCADE. Sharing a row would
    mean deleting either conversation destroys the other's attachment; the
    retention reaper would then silently gut branched threads.
    """
    user = await _make_user(db)
    run = uuid.uuid4()
    payload = b"\x89PNG\r\n\x1a\n-fake-image-bytes"
    conv, src = await _make_run(
        db, user, texts=[("user", "look")], run_id=run, attach_to_first=payload
    )
    src_att = (
        await db.execute(select(MessageAttachment).where(MessageAttachment.message_id == src[0].id))
    ).scalar_one()

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=None,
    )
    copied_msg = (
        await db.execute(select(Message).where(Message.conversation_id == new_conv.id))
    ).scalar_one()
    new_att = (
        await db.execute(
            select(MessageAttachment).where(MessageAttachment.message_id == copied_msg.id)
        )
    ).scalar_one()

    assert new_att.id != src_att.id, "must be a NEW row, not the same one re-pointed"
    assert new_att.media_type == "image/png"
    assert new_att.byte_size == len(payload)
    assert new_att.filename == "shot.png"
    assert bytes(new_att.data) == bytes(src_att.data), "attachment ciphertext verbatim"
    assert await decrypt_attachment_data(db, new_att.data, user.id) == payload


@pytest.mark.asyncio
async def test_deleting_the_source_leaves_the_branch_attachment_intact(db):
    """The consequence of duplication, asserted directly — this is the property
    that actually matters to a user whose automation conversation was reaped."""
    user = await _make_user(db)
    run = uuid.uuid4()
    payload = b"keep-me"
    conv, src = await _make_run(
        db, user, texts=[("user", "look")], run_id=run, attach_to_first=payload
    )

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=None,
    )

    await db.execute(text("DELETE FROM conversations WHERE id = :i"), {"i": conv.id})
    await db.flush()

    copied_msg = (
        await db.execute(select(Message).where(Message.conversation_id == new_conv.id))
    ).scalar_one()
    surviving = (
        await db.execute(
            select(MessageAttachment).where(MessageAttachment.message_id == copied_msg.id)
        )
    ).scalar_one()
    assert await decrypt_attachment_data(db, surviving.data, user.id) == payload


# ---------------------------------------------------------------------------
# The new conversation's own shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_branch_records_its_provenance_and_counts(db):
    user = await _make_user(db)
    run = uuid.uuid4()
    source_automation = (await _make_automation(db, user)).id
    conv, _ = await _make_run(db, user, texts=[("user", "a"), ("assistant", "b")], run_id=run)

    new_conv = await branch_conversation_from_run(
        db,
        source_conversation_id=conv.id,
        automation_run_id=run,
        user_id=user.id,
        title="Branched",
        branched_from_automation_id=source_automation,
    )
    assert new_conv.user_id == user.id
    assert new_conv.branched_from_automation_id == source_automation
    assert new_conv.message_count == 2
    assert new_conv.id != conv.id
