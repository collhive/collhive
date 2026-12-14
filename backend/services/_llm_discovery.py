"""Query helpers for LLM provider model discovery.

Private to ``backend/llm_discovery/discoverer.py`` — the module
``discover_models`` lives in. Every function here takes the CALLER's
already-open ``db`` and never opens one of its own — not because this is a
hot path (it isn't: ``discover_models`` is reached only from
``backend/services/providers.py::discover_provider_models``, an
admin-triggered, request-scoped endpoint, not the chat-turn dispatch path),
but simply because its only caller is a service that already owns a
session (``discover_provider_models`` opens one via ``services/_session.py``
and passes it down). This module's sole purpose is to keep
``backend/llm_discovery/discoverer.py`` from having to import
``sqlalchemy``/``backend.db.models`` itself.

No branching/HTTP logic lives here — every function is a thin, literal
wrapper around one query, unchanged from what used to live inline in
``backend/llm_discovery/discoverer.py``. The HTTP fetch, response parsing,
and already-added annotation stay there exactly as before.

Do NOT add a function here that opens its own session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.models.credentials import LlmProviderCredential
from backend.db.models.providers import LlmModel
from backend.services.credential_crypto import decrypt_column

if TYPE_CHECKING:
    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncSession


async def get_decrypted_credential(db: AsyncSession, provider_id: UUID) -> Row | None:
    """Wraps the original ``discover_models``'s credential-decryption query."""
    result = await db.execute(
        select(decrypt_column(LlmProviderCredential.api_key).label("api_key")).where(
            LlmProviderCredential.provider_id == provider_id
        )
    )
    return result.one_or_none()


async def existing_model_identifiers(db: AsyncSession, provider_id: UUID) -> set[str]:
    """Wraps the original ``discover_models``'s already-added-models query."""
    result = await db.execute(
        select(LlmModel.model_identifier).where(LlmModel.provider_id == provider_id)
    )
    return {row[0] for row in result}
