"""Persistence helpers for the admin chat conversation.

Private db-taking helper — moved verbatim out of
``backend/admin_agent/persistence.py``. Every function here takes the
CALLER's already-open ``db`` session and never opens one of its own — its one
caller, ``backend/services/admin_chat.py``, already opens a session per call
via the ``services._session`` seam (see that module's docstring for why:
session-per-call rather than one session across a WS turn, since every
persistence helper here commits internally). Reuses
``backend.services._conversations_crypto`` for the same per-user
message-encryption helper the conversations domain uses — a deliberate
cross-domain reuse, not a duplication (see the service-layer re-scoping
note: admin-chat rows and conversation rows are different tables, and this
module defines no HKDF/pgcrypto of its own).
"""

import logging
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agents._history import (
    LoadedHistory,
    estimate_tokens,
    fit_history,
    summary_block,
)
from backend.constants import CHARS_PER_TOKEN, DEFAULT_HISTORY_MAX_TOKENS, HISTORY_LOAD_CHUNK
from backend.db.models.admin_chat import AdminChatConversation, AdminChatMessage
from backend.db.models.platform import SystemConfig
from backend.services._conversations_crypto import decrypt_message_content, encrypt_message_content
from backend.services.conversation_summary import load_rolling_summary

logger = logging.getLogger(__name__)


async def _next_sequence(db: AsyncSession, conversation_id: UUID) -> int:
    from sqlalchemy import func

    result = await db.execute(
        select(func.coalesce(func.max(AdminChatMessage.sequence), -1)).where(
            AdminChatMessage.conversation_id == conversation_id
        )
    )
    return (result.scalar_one() or 0) + 1


async def get_or_create_admin_conversation(
    db: AsyncSession, user_id: UUID
) -> AdminChatConversation:
    result = await db.execute(
        select(AdminChatConversation).where(AdminChatConversation.user_id == user_id)
    )
    conv = result.scalar_one_or_none()
    if conv is not None:
        return conv
    conv = AdminChatConversation(user_id=user_id)
    db.add(conv)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        result = await db.execute(
            select(AdminChatConversation).where(AdminChatConversation.user_id == user_id)
        )
        conv = result.scalar_one()
    return conv


async def persist_admin_user_message(
    db: AsyncSession,
    conversation: AdminChatConversation,
    content: str,
) -> AdminChatMessage:
    seq = await _next_sequence(db, conversation.id)
    encrypted = await encrypt_message_content(db, content, conversation.user_id)
    msg = AdminChatMessage(
        conversation_id=conversation.id,
        sequence=seq,
        role="user",
        content=encrypted,
    )
    db.add(msg)
    await db.commit()
    return msg


async def persist_admin_assistant_message(
    db: AsyncSession,
    conversation: AdminChatConversation,
    content: str,
    *,
    agent_actions: list[dict] | None = None,
    trace_events: list[dict] | None = None,
) -> AdminChatMessage:
    seq = await _next_sequence(db, conversation.id)
    encrypted = await encrypt_message_content(db, content, conversation.user_id)
    msg = AdminChatMessage(
        conversation_id=conversation.id,
        sequence=seq,
        role="assistant",
        content=encrypted,
        agent_actions=agent_actions or None,
        trace_events=trace_events or None,
    )
    db.add(msg)
    await db.commit()
    return msg


async def load_admin_history_for_llm(
    db: AsyncSession,
    conversation: AdminChatConversation,
    user_id: UUID,
) -> LoadedHistory:
    """The Admin Assistant's CANDIDATE history: decrypted
    ``{"role", "content"}`` dicts, oldest first, read newest first until their
    estimated size reaches ``system_config.history_max_tokens`` - the same token
    sizing as chat's (it replaced the last-20-messages rule). Each model
    call then fits what its own model's window leaves room for
    (``HistoryFit``, kind ``admin_assistant``), with the same rolling summary of
    what does not fit, stored on this conversation.

    Used to pass prior turns to the LLM before persisting the current user
    message. Failures on individual message decryption are skipped (logged at
    DEBUG level).
    """
    cap = (await db.execute(select(SystemConfig.history_max_tokens).limit(1))).scalar_one_or_none()
    if not isinstance(cap, int) or cap <= 0:
        cap = DEFAULT_HISTORY_MAX_TOKENS
    ratio = float(CHARS_PER_TOKEN)
    newest_first: list[dict] = []
    sequences_newest_first: list[int] = []
    chars = 0
    last_sequence: int | None = None
    while True:
        query = (
            select(AdminChatMessage)
            .where(AdminChatMessage.conversation_id == conversation.id)
            .order_by(AdminChatMessage.sequence.desc())
            .limit(HISTORY_LOAD_CHUNK)
        )
        if last_sequence is not None:
            query = query.where(AdminChatMessage.sequence < last_sequence)
        rows = list((await db.execute(query)).scalars().all())
        if not rows:
            break
        # The files a prompt carried, named after its text (never their bytes).
        from backend.services import admin_chat_files

        files = await admin_chat_files.files_of_messages(db, conversation.id, [m.id for m in rows])
        for m in rows:
            try:
                # A savepoint: a failed decrypt aborts only itself, never the
                # transaction the rest of the load (and the summary read) uses.
                async with db.begin_nested():
                    content = await decrypt_message_content(db, m.content, user_id)
                if m.role == "user" and m.id in files:
                    content += admin_chat_files.prompt_note(files[m.id])
            except Exception:
                logger.debug(
                    "Skipping undecryptable admin history message seq=%s conv=%s",
                    m.sequence,
                    conversation.id,
                )
                continue
            newest_first.append({"role": m.role, "content": content})
            sequences_newest_first.append(int(m.sequence))
            chars += len(content)
        last_sequence = rows[-1].sequence
        if estimate_tokens(chars, ratio) > cap or len(rows) < HISTORY_LOAD_CHUNK:
            break
    summary = await load_rolling_summary(db, conversation.id, user_id, scope="admin")
    summary_chars = len(summary_block(summary.text)) if summary.enabled and summary.text else 0
    ordered = list(reversed(newest_first))
    ordered_sequences = list(reversed(sequences_newest_first))
    kept = fit_history(ordered, fixed_chars=summary_chars, window=cap, reserve=0, ratio=ratio)
    history = LoadedHistory(kept, ordered_sequences[len(ordered) - len(kept) :])
    history.chars_per_token = ratio
    if summary.enabled:
        history.summary = summary
        if history.sequences:
            history.older_max_sequence = (
                await db.execute(
                    select(func.max(AdminChatMessage.sequence)).where(
                        AdminChatMessage.conversation_id == conversation.id,
                        AdminChatMessage.sequence < history.sequences[0],
                    )
                )
            ).scalar_one_or_none()
    return history


async def reset_admin_conversation(db: AsyncSession, user_id: UUID) -> AdminChatConversation:
    await db.execute(delete(AdminChatConversation).where(AdminChatConversation.user_id == user_id))
    conv = AdminChatConversation(user_id=user_id)
    db.add(conv)
    await db.commit()
    return conv


async def scrub_admin_message(
    db: AsyncSession, conversation: AdminChatConversation, message_id: UUID, values: list[str]
) -> bool:
    """Replace each of *values* in the stored (encrypted) content of one message of the
    conversation by ``[secret removed]`` (a secret the admin typed into the chat
    is not kept in the history). ``False`` when the message is gone or held none of them."""
    from backend.admin_agent.scrub import scrub_text

    msg = (
        await db.execute(
            select(AdminChatMessage).where(
                AdminChatMessage.id == message_id,
                AdminChatMessage.conversation_id == conversation.id,
            )
        )
    ).scalar_one_or_none()
    if msg is None:
        return False
    plain = await decrypt_message_content(db, msg.content, conversation.user_id)
    cleaned = scrub_text(plain, values)
    if cleaned == plain:
        return False
    msg.content = await encrypt_message_content(db, cleaned, conversation.user_id)
    await db.commit()
    return True


async def scrub_admin_conversation(
    db: AsyncSession, conversation: AdminChatConversation, values: list[str]
) -> int:
    """Replace each of *values* in EVERYTHING the admin's conversation stores: every message's
    content (encrypted), its stored trace events and actions, and the rolling summary. A secret
    typed in one turn and stored by a tool in a later one is in the earlier turns' rows too.
    Returns the number of rows changed."""
    from backend.admin_agent.scrub import (
        DEBUG_TRUNCATION_CHARS,
        is_debug_payload_event,
        scrub,
        scrub_text,
    )

    changed = 0
    messages = (
        (
            await db.execute(
                select(AdminChatMessage).where(AdminChatMessage.conversation_id == conversation.id)
            )
        )
        .scalars()
        .all()
    )
    for msg in messages:
        touched = False
        try:
            plain = await decrypt_message_content(db, msg.content, conversation.user_id)
        except Exception:  # an undecryptable row holds nothing we can read
            plain = None
        if plain is not None:
            cleaned = scrub_text(plain, values)
            if cleaned != plain:
                msg.content = await encrypt_message_content(db, cleaned, conversation.user_id)
                touched = True
        for column in ("trace_events", "agent_actions", "draft_data"):
            current = getattr(msg, column)
            if current is not None:
                # Only a stored debug payload event holds strings a debug cut can have truncated.
                if column == "trace_events" and isinstance(current, list):
                    cleaned_json = [
                        scrub(
                            ev,
                            values,
                            truncated_at=DEBUG_TRUNCATION_CHARS
                            if is_debug_payload_event(ev)
                            else None,
                        )
                        for ev in current
                    ]
                else:
                    cleaned_json = scrub(current, values)
                if cleaned_json != current:
                    setattr(msg, column, cleaned_json)
                    touched = True
        changed += touched
    if conversation.rolling_summary is not None:
        try:
            summary = await decrypt_message_content(
                db, conversation.rolling_summary, conversation.user_id
            )
            cleaned = scrub_text(summary, values)
            if cleaned != summary:
                conversation.rolling_summary = await encrypt_message_content(
                    db, cleaned, conversation.user_id
                )
                changed += 1
        except Exception:
            # Never the value: only that the summary could not be read.
            logger.warning(
                "Could not read the rolling summary of admin conversation %s to scrub it",
                conversation.id,
            )
    await db.commit()
    return changed
