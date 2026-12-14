from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class AdminChatFileOut(BaseModel):
    """A file of the Assistant's conversation: one the admin attached to a prompt
    (``upload``) or one a tool produced (``download``). Never its bytes: the download route has
    them."""

    id: UUID
    number: int
    token: str
    direction: str
    name: str
    content_type: str
    size: int
    # The bytes were dropped (past retention); the chip stays.
    expired: bool


class AdminChatMessageOut(BaseModel):
    id: UUID
    sequence: int
    role: str
    content: str
    agent_actions: list[dict] | None = None
    draft_data: dict | None = None
    trace_events: list[dict] | None = None
    files: list[AdminChatFileOut] = []
    created_at: datetime


class AdminChatConversationOut(BaseModel):
    id: UUID
    created_at: datetime
    messages: list[AdminChatMessageOut] = []
