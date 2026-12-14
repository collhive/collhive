"""Channel names of the bus.

Built here and only here, so no caller spells a channel by hand. A name is
lowercase ``[a-z0-9_]`` and short enough for every backend (Postgres: 63 bytes).
"""

from __future__ import annotations

from uuid import UUID

QUEUE_CHANNEL = "chat_queue"


def conv_channel(conversation_id: UUID) -> str:
    """A conversation's live frames, and the control messages to its turn."""
    return f"conv_{conversation_id.hex}"


def user_channel(user_id: UUID) -> str:
    """A user's channel: their sidebar dots, and the relay between their
    desktop and the process running their turn."""
    return f"user_{user_id.hex}"


def queue_channel() -> str:
    """The runner queue's wake-up channel (used by the
    runner workers)."""
    return QUEUE_CHANNEL
