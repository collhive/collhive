"""Response model of ``GET /api/dashboard`` - the employee chat's cross-persona overview.

Everything here belongs to the caller: the endpoint reads only their own
conversations and their own automation instances. Titles are decrypted with the
owner's key as every conversation read does; nothing here is logged.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from backend.schemas.conversations import ActiveTurnConfirmOut, ConversationSummary


class DashboardPause(BaseModel):
    """Why a conversation's latest turn is paused (``needs_input``)."""

    reason: str = Field(
        description="tool_confirm | tool_limit | user_choice | desktop - the turn's wait reason."
    )
    confirm: ActiveTurnConfirmOut | None = Field(
        default=None,
        description=(
            "The stored tool card of a turn paused for tool_confirm - the same "
            "tool, server and arguments the conversation shows. Approve / Decline "
            "answer it with the ordinary tool_confirm_reply frame."
        ),
    )


class DashboardConversation(BaseModel):
    conversation: ConversationSummary
    pause: DashboardPause | None = None


class DashboardRun(BaseModel):
    """One automation run of the caller's own instances."""

    run_id: UUID
    automation_id: UUID = Field(description="The blueprint id the automation's page is keyed by.")
    display_name: str
    persona_id: UUID | None = None
    status: str
    trigger: str
    started_at: datetime
    finished_at: datetime | None = None
    conversation_id: UUID | None = None
    token_usage: dict | None = Field(
        default=None, description="Only when the caller's Show usage settings include tokens."
    )


class DashboardOut(BaseModel):
    conversations: list[DashboardConversation] = Field(
        description=(
            "Every conversation of the caller with a dot (working, needs input, failed, "
            "results ready, stopped; up to a bound) plus their newest few for 'Recently', "
            "newest first. A paused one carries its pause."
        )
    )
    truncated: bool = Field(
        default=False,
        description=(
            "More conversations had a dot than the bounds let through (200 shown, 1000 "
            "classified), so the per-section counts are lower bounds ('200+')."
        ),
    )
    running_runs: list[DashboardRun] = []
    recent_runs: list[DashboardRun] = []
