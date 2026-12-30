"""Request and response shapes of "Improve my prompt" (``backend/services/prompt_improvement.py``).

The draft is sent in the request body only and is never stored: the response is the whole
result, shown in a panel above the composer.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from backend.constants import MAX_CONVERSATION_PERSONAS


class PromptFileIn(BaseModel):
    """One attached file, as the composer shows it: only its name, type and size are used;
    the model never sees a file's content."""

    name: str = Field(max_length=300)
    media_type: str | None = Field(default=None, max_length=200)
    size: int | None = Field(default=None, ge=0)


class _PromptImprovementBase(BaseModel):
    draft: str = Field(
        description=(
            "The prompt being written. Not stored. Up to the service's limit, else 409 "
            "`prompt_too_long`."
        )
    )
    files: list[PromptFileIn] = Field(default_factory=list, max_length=50)

    @field_validator("draft")
    @classmethod
    def _draft_has_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("The draft is empty.")
        return value


class PromptImprovementRequest(_PromptImprovementBase):
    """``POST /api/prompt-improvement`` (the employee chat)."""

    persona_ids: list[UUID] = Field(
        default_factory=list,
        max_length=MAX_CONVERSATION_PERSONAS,
        description=(
            "The personas selected for the turn. Empty with a `conversation_id`: the "
            "conversation's own selection."
        ),
    )
    conversation_id: UUID | None = Field(
        default=None, description="The open conversation, absent for a new chat."
    )
    skill_id: UUID | None = Field(default=None, description="The `/` skill invoked for the turn.")


class AdminPromptImprovementRequest(_PromptImprovementBase):
    """``POST /api/admin/agent/prompt-improvement`` (the Studio Assistant's prompt box)."""

    page: str | None = Field(
        default=None,
        max_length=500,
        description="The path of the Studio page the admin has open, e.g. `/admin/models`.",
    )


class PromptChangeOut(BaseModel):
    text: str


class PromptImprovementOut(BaseModel):
    """The result. Exactly one of three shapes: a block (`blocked`, `message` is the chat
    policy's refusal, no rewrite), an unchanged draft (`changes` empty, `rewrite` is the draft:
    "already clear") or a rewrite with the reasons."""

    blocked: bool = False
    message: str | None = None
    changes: list[PromptChangeOut] = Field(default_factory=list)
    rewrite: str | None = None
