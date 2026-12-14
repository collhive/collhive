"""Query helpers for the model-resolution hot path.

Private to ``backend/providers/registry.py`` — the module ``resolve_model``/
``is_model_available`` live in, on the chat-dispatch hot path. Every
function here takes the CALLER's already-open ``db`` session and never
opens one of its own: ``registry.py``'s whole reason for existing is the
in-process model cache that avoids a second connection per turn (see that
file's cache-invalidation comment block), so a query helper here opening
its own session would defeat the purpose. Mirrors
``backend/services/_supervisor.py``'s established shape for a different
domain on the same dispatch path.

No caching/branching logic lives here — every function is a thin, literal
wrapper around one query, unchanged from what used to live inline in
``backend/providers/registry.py``. The cache dict, TTL check, and
``_build_model`` construction stay there exactly as before; this module
only stops that file from having to import ``sqlalchemy``/
``backend.db.models`` itself.

Do NOT add a function here that opens its own session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.models.credentials import LlmProviderCredential
from backend.db.models.providers import LlmModel, LlmProvider
from backend.services.credential_crypto import decrypt_column

if TYPE_CHECKING:
    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncSession


async def get_model_and_provider_enabled(db: AsyncSession, model_id: UUID) -> Row | None:
    """Wraps the original ``is_model_available``'s enabled-flags query."""
    result = await db.execute(
        select(LlmModel.enabled, LlmProvider.enabled)
        .join(LlmProvider, LlmModel.provider_id == LlmProvider.id)
        .where(LlmModel.id == model_id)
    )
    return result.one_or_none()


async def get_model_provider_credential_row(db: AsyncSession, model_id: UUID) -> Row | None:
    """Wraps the original ``resolve_model``'s model+provider+decrypted-credential query."""
    result = await db.execute(
        select(
            LlmModel.model_identifier,
            LlmModel.display_name,
            LlmModel.enabled.label("model_enabled"),
            LlmModel.thinking_level,
            # Sent as `max_tokens` on every call to this model.
            LlmModel.max_output_tokens,
            # Sent in the provider's own form instead of the level.
            LlmModel.thinking_budget_tokens,
            # The tool result limit is resolved from these.
            LlmModel.context_window,
            LlmModel.max_tool_result_chars,
            # The model's retry policy, carried on the built model.
            LlmModel.max_retries,
            LlmModel.honor_retry_after,
            LlmModel.retry_after_max_seconds,
            LlmModel.retry_wait_strategy,
            LlmModel.retry_fixed_wait_seconds,
            LlmModel.output_retries,
            LlmProvider.kind.label("provider_kind"),
            LlmProvider.name.label("provider_name"),
            LlmProvider.base_url,
            LlmProvider.org_id,
            LlmProvider.enabled.label("provider_enabled"),
            decrypt_column(LlmProviderCredential.api_key).label("api_key"),
        )
        .join(LlmProvider, LlmModel.provider_id == LlmProvider.id)
        .join(
            LlmProviderCredential,
            LlmProviderCredential.provider_id == LlmProvider.id,
        )
        .where(LlmModel.id == model_id)
    )
    return result.one_or_none()
