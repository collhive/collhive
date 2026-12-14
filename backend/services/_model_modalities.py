"""Can this model read these attachments? — the one modality check.

A model reads an attachment when its ``llm_models.modalities`` declares the
modality ``backend.conversations.attachments.modality_for_media_type`` maps
the attachment's media type to — the rule ``backend/api/chat.py``'s gate
applies to the Supervisor's model before a turn is persisted. The same rule
decides whether a tool-less persona run's model is given the turn's bytes
 and whether a BACKUP model may be sent a turn's input when the
primary fails: the persona's backup (``PersonaSubagent``) and the
Supervisor's backup (``Supervisor.run``).

Takes the caller's open ``db`` — both callers run mid-turn on the turn's
own session (see ``backend/services/_group_subagent.py``'s docstring for why
a mid-turn lookup must not open a second connection).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from uuid import UUID

from backend.conversations.attachments import modality_for_media_type
from backend.db.models.providers import LlmModel

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def modalities_read(supported: Iterable[str], media_types: list[str]) -> bool:
    """The rule itself, for a caller that already holds the model's
    declared modalities (the expanded model list): every
    attachment's modality is among *supported*; a media type with no
    modality needs none."""
    have = set(supported)
    for media_type in media_types:
        required = modality_for_media_type(media_type)
        if required is not None and required not in have:
            return False
    return True


async def model_reads_attachments(db: AsyncSession, model_id: UUID, media_types: list[str]) -> bool:
    """True when the ``llm_models`` row *model_id* declares the modality of
    every attachment in *media_types*. A missing row, or NULL modalities,
    reads nothing; a media type with no modality needs none."""
    row = await db.get(LlmModel, model_id)
    return modalities_read(row.modalities or [] if row is not None else [], media_types)
