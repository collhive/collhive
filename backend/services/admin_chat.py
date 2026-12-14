"""Service layer for the admin assistant's persisted chat.

The one door the API surfaces (``backend/api/admin/agent.py`` HTTP read/reset
and ``backend/api/admin/agent_ws.py``'s per-turn loop) use to reach the
admin-chat conversation. Each function opens and owns its own session; the
underlying queries and the per-user encryption stay where they already
live — ``backend/services/_admin_chat_persistence.py`` and
``backend/services/_conversations_crypto.py`` (both relocated from
``backend/admin_agent/`` and ``backend/conversations/`` respectively), called here with this
service's session (the same wrapping pattern
``backend/services/conversations.py`` uses for
``backend/services/_conversations_persistence.py``).

Session-per-call (rather than one session across a WS turn) is deliberate:
every persistence helper commits internally, so each write is durable the
moment its function returns, and no connection is pinned across the turn's
LLM calls.

Takes a bare ``user_id``, not an ``Actor`` — these are user-scoped reads and
writes of the admin's OWN conversation (the admin gate lives at the
transport: ``AdminUser`` on the HTTP routes, ``authenticate_admin_ws`` on the
socket) and nothing here branches on role or writes an admin-audit row.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from backend.db.models.admin_chat import AdminChatMessage
from backend.schemas.admin_chat import (
    AdminChatConversationOut,
    AdminChatFileOut,
    AdminChatMessageOut,
)
from backend.services import admin_chat_files
from backend.services._admin_chat_persistence import (
    get_or_create_admin_conversation,
    load_admin_history_for_llm,
    persist_admin_assistant_message,
    persist_admin_user_message,
    reset_admin_conversation,
    scrub_admin_conversation,
    scrub_admin_message,
)
from backend.services._conversations_crypto import try_decrypt_message_content
from backend.services._session import session


async def get_conversation_with_messages(user_id: UUID) -> AdminChatConversationOut:
    """The admin's persisted conversation, decrypted (creates an empty one on
    first call). A message that fails decryption renders as
    ``"[decryption error]"`` rather than failing the whole read."""
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)

        result = await db.execute(
            select(AdminChatMessage)
            .where(AdminChatMessage.conversation_id == conv.id)
            .order_by(AdminChatMessage.sequence)
        )
        raw_msgs = result.scalars().all()

        files = await admin_chat_files.files_of_messages(db, conv.id, [m.id for m in raw_msgs])
        messages: list[AdminChatMessageOut] = []
        for m in raw_msgs:
            # A savepoint: one bad row must not spoil the ones after it.
            content = await try_decrypt_message_content(db, m.content, user_id)
            if content is None:
                content = "[decryption error]"
            messages.append(
                AdminChatMessageOut(
                    id=m.id,
                    sequence=m.sequence,
                    role=m.role,
                    content=content,
                    agent_actions=m.agent_actions,
                    draft_data=m.draft_data,
                    trace_events=m.trace_events,
                    files=[
                        AdminChatFileOut(
                            id=f.id,
                            number=f.number,
                            token=f.token,
                            direction=f.direction,
                            name=f.name,
                            content_type=f.content_type,
                            size=f.size,
                            expired=f.expired,
                        )
                        for f in files.get(m.id, [])
                    ],
                    created_at=m.created_at,
                )
            )

        return AdminChatConversationOut(
            id=conv.id,
            created_at=conv.created_at,
            messages=messages,
        )


async def reset_conversation(user_id: UUID) -> AdminChatConversationOut:
    """Hard-delete the admin's conversation history and start a fresh one."""
    async with session() as db:
        conv = await reset_admin_conversation(db, user_id)
        return AdminChatConversationOut(
            id=conv.id,
            created_at=conv.created_at,
            messages=[],
        )


async def load_history_for_llm(user_id: UUID) -> list[dict]:
    """The prior turns as ``{"role", "content"}`` dicts, decrypted, sized by tokens
    (``system_config.history_max_tokens``) and carrying the
    conversation's rolling summary (a ``LoadedHistory``).

    Creates the conversation when none exists yet, so the subsequent
    ``persist_user_message`` call appends to the same row either way.
    """
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        return await load_admin_history_for_llm(db, conv, user_id)


async def persist_user_message(user_id: UUID, content: str) -> UUID:
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        return (await persist_admin_user_message(db, conv, content)).id


async def scrub_message(user_id: UUID, message_id: UUID, values: list[str]) -> bool:
    """Remove secret *values* from one stored message of the admin's conversation."""
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        return await scrub_admin_message(db, conv, message_id, values)


async def persist_assistant_message(
    user_id: UUID,
    content: str,
    *,
    agent_actions: list[dict] | None = None,
    trace_events: list[dict] | None = None,
) -> UUID:
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        return (
            await persist_admin_assistant_message(
                db,
                conv,
                content,
                agent_actions=agent_actions,
                trace_events=trace_events,
            )
        ).id


async def scrub_conversation(user_id: UUID, values: list[str]) -> int:
    """Remove secret *values* from everything the admin's conversation stores."""
    async with session() as db:
        conv = await get_or_create_admin_conversation(db, user_id)
        return await scrub_admin_conversation(db, conv, values)
