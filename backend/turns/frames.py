"""The frames of the user channel: what every chat socket
of a user receives about their conversations, whichever conversation it is
watching. They carry ids, the activity and a title - never message content -
and are delivered to the owner only (``TurnRunner.publish_user``).

Wire schemas: ``backend/api/schemas/chat.py`` (``ConversationActivityFrame`` and
the others); documented in ``docs/architecture/web-chat-events.md``."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from backend.db.constants import ConversationActivity


def activity_frame(
    conversation_id: UUID, activity: ConversationActivity | str | None
) -> dict[str, Any]:
    """The conversation's sidebar dot changed (``None``: no dot)."""
    return {
        "type": "conversation_activity",
        "conversation_id": str(conversation_id),
        "activity": str(activity) if activity is not None else None,
    }


def seen_frame(conversation_id: UUID) -> dict[str, Any]:
    """The owner has seen the conversation's latest reply (clears its end dot)."""
    return {"type": "conversation_seen", "conversation_id": str(conversation_id)}


def added_frame(conversation_id: UUID) -> dict[str, Any]:
    """A conversation was created (the sidebar fetches it)."""
    return {"type": "conversation_added", "conversation_id": str(conversation_id)}


def renamed_frame(conversation_id: UUID, title: str) -> dict[str, Any]:
    """The owner renamed a conversation."""
    return {
        "type": "conversation_renamed",
        "conversation_id": str(conversation_id),
        "title": title,
    }


def title_updated_frame(conversation_id: UUID, title: str) -> dict[str, Any]:
    """A conversation's generated title is ready."""
    return {
        "type": "conversation_title_updated",
        "conversation_id": str(conversation_id),
        "title": title,
    }


def deleted_frame(conversation_id: UUID) -> dict[str, Any]:
    """A conversation was deleted."""
    return {"type": "conversation_deleted", "conversation_id": str(conversation_id)}


def run_state_frame(instance_id: UUID, run_id: UUID, status: str) -> dict[str, Any]:
    """One of the owner's automation runs started (``running``) or finished."""
    return {
        "type": "automation_run_state",
        "instance_id": str(instance_id),
        "run_id": str(run_id),
        "status": status,
    }


def resync_frame(conversation_id: UUID | None = None) -> dict[str, Any]:
    """Frames may have been missed (the bus reconnected, or a frame of the turn
    arrived out of sequence): the client re-reads the list and the conversation."""
    return {
        "type": "resync",
        "conversation_id": str(conversation_id) if conversation_id is not None else None,
    }
