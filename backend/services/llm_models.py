"""Service layer for the admin LLM Models domain.

Moved verbatim (behavior-preserving) out of ``backend/api/admin/llm_models.py``
— mirrors ``backend/services/skills.py``'s convention: service functions are
HTTP-agnostic (never import or raise ``fastapi.HTTPException``, only
``backend.services.errors.ServiceError`` subclasses) so they can be called
directly by either a REST handler (``backend/api/admin/llm_models.py``) or an
Admin Control MCP tool (``backend/admin_agent/tools/llm_models.py`` /
``llm_models_write.py``). Each caller translates a raised ``ServiceError``
into its own transport's error shape.

All validation (provider exists, model belongs to the given provider) and
the ``write_admin_action`` audit writes live here now — preserving the exact
``AdminActionType``s and payload shapes the pre-refactor REST handlers used
(``MODEL_CREATED``/``MODEL_UPDATED``/``MODEL_DELETED`` for create/update/
delete, ``CONFIG_FIX_APPLIED`` for enable/disable), so the REST path and the
Admin Control tools produce IDENTICAL ``llm_models`` rows AND IDENTICAL
``audit_admin_actions`` rows regardless of entry path.

Every function keeps the pre-refactor nested-route shape — ``provider_id``
required alongside ``model_id`` — including the "model exists but belongs to
a different provider" 404, preserved exactly as ``NotFoundError``. The
``_check_model_delete_blockers`` guard (a model referenced by system config,
a persona's model, a shared skill's subagent-model override, or any audit
history) lives here; ``delete_model`` raises ``ConflictError`` with the blocker
detail instead of the pre-refactor 409, per the error-mapping
convention.

Provider CRUD (including the ``api_key`` secret paths — create, patch,
rotate-key, enable, disable, delete) intentionally stays OUT of this module
and out of the Admin Control tool surface entirely — see
``backend/services/providers.py``'s module docstring.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from pydantic_ai.profiles.anthropic import ANTHROPIC_THINKING_BUDGET_MAP, anthropic_model_profile
from sqlalchemy import delete, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import (
    ANTHROPIC_THINKING_BUDGET_MIN,
    LLM_MAX_RETRIES_MAX,
    LLM_MAX_RETRIES_MIN,
    LLM_OUTPUT_RETRIES_MAX,
    LLM_OUTPUT_RETRIES_MIN,
    MAX_OUTPUT_TOKENS_MAX,
    MAX_OUTPUT_TOKENS_MIN,
    RETRY_AFTER_MAX_SECONDS_MAX,
    RETRY_AFTER_MAX_SECONDS_MIN,
    RETRY_FIXED_WAIT_SECONDS_MAX,
    RETRY_FIXED_WAIT_SECONDS_MIN,
    THINKING_BUDGET_TOKENS_MAX,
    THINKING_BUDGET_TOKENS_MIN,
    TOOL_RESULT_CHARS_MAX,
    TOOL_RESULT_CHARS_MIN,
)
from backend.db.constants import AdminActionStatus, AdminActionType, ProviderKind
from backend.db.models.governance import AuditEvent
from backend.db.models.providers import LlmModel, LlmProvider
from backend.providers.registry import clear_model_cache
from backend.providers.thinking_budget import (
    thinking_budget_unsupported_reason,
)
from backend.providers.tool_result_limit import context_window_chars
from backend.schemas.llm_models import (
    ModelAssignment,
    ModelCreate,
    ModelDeleteBlockers,
    ModelPatch,
    ModelResponse,
    RetrySettingError,
    RetrySettingField,
)
from backend.schemas.model_chains import ModelDeleteChainImpact
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.model_chains import chains_losing_members, constraint_name
from backend.services.model_settings import MODEL_FK_NAMES, models_using
from backend.telemetry.writer import write_admin_action


def model_to_response(model: LlmModel, provider_kind: str) -> ModelResponse:
    """Serialize an ``LlmModel`` ORM row to its API response shape.
    *provider_kind* is its provider's ``kind`` (whether the model
    takes a thinking budget depends on it)."""
    unsupported = thinking_budget_unsupported_reason(provider_kind, model.model_identifier)
    return ModelResponse(
        id=model.id,
        provider_id=model.provider_id,
        model_identifier=model.model_identifier,
        display_name=model.display_name,
        context_window=model.context_window,
        cost_per_1k_input_tokens=model.cost_per_1k_input_tokens,
        cost_per_1k_output_tokens=model.cost_per_1k_output_tokens,
        thinking_level=model.thinking_level,
        modalities=model.modalities,
        enabled=model.enabled,
        max_retries=model.max_retries,
        honor_retry_after=model.honor_retry_after,
        retry_after_max_seconds=model.retry_after_max_seconds,
        retry_wait_strategy=model.retry_wait_strategy,
        retry_fixed_wait_seconds=model.retry_fixed_wait_seconds,
        output_retries=model.output_retries,
        max_output_tokens=model.max_output_tokens,
        max_tool_result_chars=model.max_tool_result_chars,
        thinking_budget_tokens=model.thinking_budget_tokens,
        thinking_budget_supported=unsupported is None,
        thinking_budget_unsupported_reason=unsupported,
        created_at=model.created_at,
    )


RETRY_SETTING_FIELDS: tuple[RetrySettingField, ...] = (
    "max_retries",
    "honor_retry_after",
    "retry_after_max_seconds",
    "retry_wait_strategy",
    "retry_fixed_wait_seconds",
    "output_retries",
)

# (min, max, the sentence's unit) per bounded integer setting — the same
# bounds as migration 0131's CHECKs (backend/constants.py).
_RETRY_BOUNDS: dict[str, tuple[int, int, str]] = {
    "max_retries": (LLM_MAX_RETRIES_MIN, LLM_MAX_RETRIES_MAX, "Retries before moving on"),
    "retry_after_max_seconds": (
        RETRY_AFTER_MAX_SECONDS_MIN,
        RETRY_AFTER_MAX_SECONDS_MAX,
        "The longest Retry-After wait to honour (seconds)",
    ),
    "retry_fixed_wait_seconds": (
        RETRY_FIXED_WAIT_SECONDS_MIN,
        RETRY_FIXED_WAIT_SECONDS_MAX,
        "The fixed wait between retries (seconds)",
    ),
    "output_retries": (
        LLM_OUTPUT_RETRIES_MIN,
        LLM_OUTPUT_RETRIES_MAX,
        "Output retries (times the model is re-asked for a usable reply)",
    ),
}


def _retry_setting_error(code: str, field: RetrySettingField, message: str) -> ValidationError:
    """A 422 refusing a model's retry setting, with the
    structured detail the REST adapter returns (``RetrySettingError``). The
    message is the exception's text, so the Admin Assistant's refusal reads
    the same sentence."""
    return ValidationError(
        message,
        detail=RetrySettingError(code=code, field=field, message=message).model_dump(),  # type: ignore[arg-type]
    )


def validate_retry_settings(values: dict[str, object]) -> None:
    """Refuse retry settings outside the retry bounds (``ValidationError``,
    422, a ``RetrySettingError`` detail). Checks only the retry fields
    present in *values* — a create passes all six, a patch only those it
    sets. An explicit ``None`` is refused (``required``): every column is NOT
    NULL. Types are the schemas' job (``StrictInt``), not this check's. The
    same bounds as migration 0131's CHECKs, checked here first so a refusal
    is a clear 422, not a 500. The one check shared by the REST routes and
    the Admin Assistant's model tools."""
    # The optional max output tokens — null clears it, a number is
    # bounds-checked (same structured 422).
    tokens = values.get("max_output_tokens")
    if tokens is not None and not MAX_OUTPUT_TOKENS_MIN <= tokens <= MAX_OUTPUT_TOKENS_MAX:  # type: ignore[operator]
        raise _retry_setting_error(
            "out_of_range",
            "max_output_tokens",
            f"Max output tokens must be between {MAX_OUTPUT_TOKENS_MIN} "
            f"and {MAX_OUTPUT_TOKENS_MAX}, or empty for the provider's default.",
        )
    # The optional thinking budget — null clears it, a number is
    # bounds-checked. Whether the model takes one: ``validate_thinking_budget``.
    budget = values.get("thinking_budget_tokens")
    if (
        budget is not None
        and not THINKING_BUDGET_TOKENS_MIN <= budget <= THINKING_BUDGET_TOKENS_MAX  # type: ignore[operator]
    ):
        raise _retry_setting_error(
            "out_of_range",
            "thinking_budget_tokens",
            f"Thinking budget must be between {THINKING_BUDGET_TOKENS_MIN} "
            f"and {THINKING_BUDGET_TOKENS_MAX} tokens, or empty for the thinking level only.",
        )
    # The optional max tool result size — null clears it (back to
    # automatic), a number is bounds-checked.
    chars = values.get("max_tool_result_chars")
    if chars is not None and not TOOL_RESULT_CHARS_MIN <= chars <= TOOL_RESULT_CHARS_MAX:  # type: ignore[operator]
        raise _retry_setting_error(
            "out_of_range",
            "max_tool_result_chars",
            f"Max tool result size must be between {TOOL_RESULT_CHARS_MIN} "
            f"and {TOOL_RESULT_CHARS_MAX} characters, or empty for automatic.",
        )
    for field in RETRY_SETTING_FIELDS:
        if field not in values:
            continue
        value = values[field]
        if value is None:
            raise _retry_setting_error("required", field, f"{field} cannot be empty.")
        bounds = _RETRY_BOUNDS.get(field)
        if bounds is None:
            continue
        low, high, label = bounds
        if not low <= value <= high:  # type: ignore[operator]
            raise _retry_setting_error(
                "out_of_range", field, f"{label} must be between {low} and {high}."
            )


def _anthropic_thinking_budget(
    kind: str, model_identifier: str, thinking_level: str | None
) -> int | None:
    """The ``budget_tokens`` pydantic-ai sends for an Anthropic model with a
    thinking level, or ``None`` when none is sent: another provider kind, no
    level, ``off``, or a model whose profile uses adaptive thinking (no
    budget). Anthropic rejects a ``max_tokens`` not greater than it."""
    if kind != ProviderKind.ANTHROPIC.value or thinking_level in (None, "off"):
        return None
    profile = anthropic_model_profile(model_identifier)
    if profile is not None and profile.get("anthropic_supports_adaptive_thinking", False):
        return None
    return ANTHROPIC_THINKING_BUDGET_MAP.get(thinking_level)  # type: ignore[arg-type]


def validate_thinking_budget(
    thinking_budget_tokens: int | None,
    *,
    thinking_level: str | None,
    provider_kind: str,
    model_identifier: str,
) -> None:
    """Refuse a thinking budget the model cannot take, checked on
    the EFFECTIVE values after a create or patch, so a later change of thinking
    level that would strand a stored budget is refused too. Three rules, each a
    structured 422 on ``thinking_budget_tokens``: the model must take a budget
    at all (``thinking_budget_unsupported``; ``backend.providers.
    thinking_budget`` owns the rule), an Anthropic budget must reach the API's
    own minimum (``out_of_range``), and thinking must not be ``off``
    (``thinking_off``). The budget against Max output tokens is
    ``validate_output_cap``'s."""
    if thinking_budget_tokens is None:
        return
    reason = thinking_budget_unsupported_reason(provider_kind, model_identifier)
    if reason is not None:
        raise _retry_setting_error(
            "thinking_budget_unsupported",
            "thinking_budget_tokens",
            f"{reason} Clear the thinking budget.",
        )
    if (
        provider_kind == ProviderKind.ANTHROPIC.value
        and thinking_budget_tokens < ANTHROPIC_THINKING_BUDGET_MIN
    ):
        raise _retry_setting_error(
            "out_of_range",
            "thinking_budget_tokens",
            "An Anthropic thinking budget must be at least "
            f"{ANTHROPIC_THINKING_BUDGET_MIN} tokens.",
        )
    if thinking_level == "off":
        raise _retry_setting_error(
            "thinking_off",
            "thinking_budget_tokens",
            "Thinking is off. Clear the thinking budget or pick a thinking level.",
        )


def validate_output_cap(
    max_output_tokens: int | None,
    *,
    context_window: int | None,
    thinking_level: str | None,
    provider_kind: str,
    model_identifier: str,
    thinking_budget_tokens: int | None = None,
) -> None:
    """Refuse a cap the model cannot honour, checked on
    the EFFECTIVE values after a create or patch — so a later change of
    thinking level, thinking budget or context window that would strand a
    stored cap is refused too (the admin changes the cap first). A cap at or
    above the context window (when known) leaves no room for the prompt; with
    a thinking budget the cap must be larger than that budget — the explicit
    one, else, for an Anthropic model with a thinking level, the
    level's. Same structured 422, ``field: max_output_tokens``."""
    if max_output_tokens is None:
        return
    if context_window is not None and max_output_tokens >= context_window:
        raise _retry_setting_error(
            "out_of_range",
            "max_output_tokens",
            f"Max output tokens ({max_output_tokens}) must be smaller than the model's "
            f"context window ({context_window}).",
        )
    if thinking_budget_tokens is not None:
        if max_output_tokens <= thinking_budget_tokens:
            raise _retry_setting_error(
                "out_of_range",
                "max_output_tokens",
                f"Max output tokens ({max_output_tokens}) must be larger than the thinking "
                f"budget ({thinking_budget_tokens}).",
            )
        return
    budget = _anthropic_thinking_budget(provider_kind, model_identifier, thinking_level)
    if budget is not None and max_output_tokens <= budget:
        raise _retry_setting_error(
            "out_of_range",
            "max_output_tokens",
            f"Max output tokens ({max_output_tokens}) must be larger than the thinking "
            f"budget of {budget} for this thinking level.",
        )


def validate_tool_result_limit(
    max_tool_result_chars: int | None, *, context_window: int | None
) -> None:
    """Refuse a "Max tool result size" at or above the context window's own
    character equivalent: one result that large could fill the
    whole window. Checked on the EFFECTIVE values after a create or patch, so
    shrinking the context window under a stored limit is refused too (the admin
    changes the limit first). Same structured 422, ``field:
    max_tool_result_chars``."""
    if max_tool_result_chars is None or context_window is None:
        return
    ceiling = context_window_chars(context_window)
    if max_tool_result_chars >= ceiling:
        raise _retry_setting_error(
            "out_of_range",
            "max_tool_result_chars",
            f"Max tool result size ({max_tool_result_chars} characters) must be smaller than "
            f"the model's context window ({context_window} tokens, about {ceiling} characters).",
        )


async def _get_provider_or_404(db: AsyncSession, provider_id: UUID) -> LlmProvider:
    provider = await db.get(LlmProvider, provider_id)
    if provider is None:
        raise NotFoundError("Provider not found")
    return provider


async def _get_model_scoped_or_404(db: AsyncSession, provider_id: UUID, model_id: UUID) -> LlmModel:
    model = await db.get(LlmModel, model_id)
    if model is None or model.provider_id != provider_id:
        raise NotFoundError("Model not found")
    return model


async def _check_model_delete_blockers(db: AsyncSession, model_id: UUID) -> ModelDeleteBlockers:
    audit_q = await db.execute(
        select(
            exists().where(
                or_(
                    AuditEvent.supervisor_model_id == model_id,
                    AuditEvent.subagent_model_id == model_id,
                )
            )
        )
    )
    has_audit = bool(audit_q.scalar())

    # A model that any model list holds — a persona's,
    # a shared skill's override, a system setting's, directly or through a
    # chain the list holds — cannot be deleted (it used to leave the lists
    # silently). One finder owns it (``model_settings.models_using``).
    users = await models_using(db, [model_id])
    system_assignments = [u.setting.value for u in users if u.kind == "system" and u.setting]
    persona_assignments = [
        ModelAssignment(id=u.id, name=u.name, via_chain=u.via_chain)
        for u in users
        if u.kind in ("persona", "persona_check") and u.id
    ]
    skill_assignments = [
        ModelAssignment(id=u.id, name=u.name, via_chain=u.via_chain)
        for u in users
        if u.kind == "skill" and u.id
    ]

    return ModelDeleteBlockers(
        audit_history=has_audit,
        system_assignments=system_assignments,
        persona_assignments=persona_assignments,
        skill_assignments=skill_assignments,
    )


async def list_models(provider_id: UUID) -> list[ModelResponse]:
    """List every model registered under one provider.

    Raises ``NotFoundError`` (HTTP 404) if ``provider_id`` doesn't exist.
    """
    async with session() as db:
        provider = await _get_provider_or_404(db, provider_id)
        result = await db.execute(select(LlmModel).where(LlmModel.provider_id == provider_id))
        return [model_to_response(m, provider.kind) for m in result.scalars().all()]


async def get_model(provider_id: UUID, model_id: UUID) -> ModelResponse:
    """Return a single model by id, scoped to its provider.

    Raises ``NotFoundError`` (HTTP 404) if ``model_id`` doesn't exist or
    belongs to a different provider than ``provider_id``.
    """
    async with session() as db:
        model = await _get_model_scoped_or_404(db, provider_id, model_id)
        provider = await _get_provider_or_404(db, provider_id)
        return model_to_response(model, provider.kind)


async def create_model(actor: Actor, provider_id: UUID, body: ModelCreate) -> ModelResponse:
    """Create a new model under a provider, write its audit row, and return it.

    Raises ``ValidationError`` (HTTP 422) for a retry setting outside its
    bounds (``validate_retry_settings``). Raises
    ``NotFoundError`` (HTTP 404) if ``provider_id`` doesn't exist.
    """
    validate_retry_settings(
        body.model_dump(
            include={
                *RETRY_SETTING_FIELDS,
                "max_output_tokens",
                "max_tool_result_chars",
                "thinking_budget_tokens",
            }
        )
    )
    validate_tool_result_limit(body.max_tool_result_chars, context_window=body.context_window)
    async with session() as db:
        provider = await _get_provider_or_404(db, provider_id)
        validate_thinking_budget(
            body.thinking_budget_tokens,
            thinking_level=body.thinking_level,
            provider_kind=provider.kind,
            model_identifier=body.model_identifier,
        )
        validate_output_cap(
            body.max_output_tokens,
            context_window=body.context_window,
            thinking_level=body.thinking_level,
            provider_kind=provider.kind,
            model_identifier=body.model_identifier,
            thinking_budget_tokens=body.thinking_budget_tokens,
        )
        model = LlmModel(
            id=uuid4(),
            provider_id=provider_id,
            model_identifier=body.model_identifier,
            display_name=body.display_name,
            context_window=body.context_window,
            cost_per_1k_input_tokens=body.cost_per_1k_input_tokens,
            cost_per_1k_output_tokens=body.cost_per_1k_output_tokens,
            thinking_level=body.thinking_level,
            modalities=[m.value for m in body.modalities],
            enabled=True,
            max_retries=body.max_retries,
            honor_retry_after=body.honor_retry_after,
            retry_after_max_seconds=body.retry_after_max_seconds,
            retry_wait_strategy=body.retry_wait_strategy.value,
            retry_fixed_wait_seconds=body.retry_fixed_wait_seconds,
            output_retries=body.output_retries,
            max_output_tokens=body.max_output_tokens,
            max_tool_result_chars=body.max_tool_result_chars,
            thinking_budget_tokens=body.thinking_budget_tokens,
        )
        db.add(model)
        await db.commit()
        clear_model_cache()
        await db.refresh(model)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.MODEL_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "model_id": str(model.id),
                "provider_id": str(provider_id),
                **body.model_dump(mode="json"),
            },
            tables_written=["llm_models"],
        )
        return model_to_response(model, provider.kind)


async def update_model(
    actor: Actor, provider_id: UUID, model_id: UUID, patch: ModelPatch
) -> ModelResponse:
    """Partially update a model, write its audit row, and return it.

    Only fields present on ``patch`` are applied (``exclude_unset``).
    Raises ``ValidationError`` (HTTP 422) for a retry setting outside its
    bounds or set to null (``validate_retry_settings``). Raises
    ``NotFoundError`` (HTTP 404) if ``model_id`` doesn't exist or
    belongs to a different provider than ``provider_id``.
    """
    updates = patch.model_dump(exclude_unset=True)
    async with session() as db:
        model = await _get_model_scoped_or_404(db, provider_id, model_id)
        # After the lookup: a missing model is a 404 whatever the patch says.
        validate_retry_settings(updates)
        provider = await _get_provider_or_404(db, provider_id)
        # The cap against the values as they will be.
        effective = {
            f: updates.get(f, getattr(model, f))
            for f in (
                "max_output_tokens",
                "context_window",
                "thinking_level",
                "thinking_budget_tokens",
            )
        }
        # The thinking budget against the model and the level, then
        # the cap against the budget.
        validate_thinking_budget(
            effective["thinking_budget_tokens"],
            thinking_level=effective["thinking_level"],
            provider_kind=provider.kind,
            model_identifier=model.model_identifier,
        )
        validate_output_cap(
            effective["max_output_tokens"],
            context_window=effective["context_window"],
            thinking_level=effective["thinking_level"],
            provider_kind=provider.kind,
            model_identifier=model.model_identifier,
            thinking_budget_tokens=effective["thinking_budget_tokens"],
        )

        # The same against the context window.
        validate_tool_result_limit(
            updates.get("max_tool_result_chars", model.max_tool_result_chars),
            context_window=updates.get("context_window", model.context_window),
        )

        for field, value in updates.items():
            setattr(model, field, value)
        await db.commit()
        clear_model_cache()
        await db.refresh(model)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.MODEL_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "model_id": str(model_id),
                **patch.model_dump(exclude_unset=True, mode="json"),
            },
            tables_written=["llm_models"],
        )
        return model_to_response(model, provider.kind)


async def enable_model(actor: Actor, provider_id: UUID, model_id: UUID) -> ModelResponse:
    """Enable a model, write its audit row, and return it.

    Raises ``NotFoundError`` (HTTP 404) if ``model_id`` doesn't exist or
    belongs to a different provider than ``provider_id``.
    """
    async with session() as db:
        model = await _get_model_scoped_or_404(db, provider_id, model_id)
        provider = await _get_provider_or_404(db, provider_id)
        model.enabled = True
        await db.commit()
        clear_model_cache()
        await db.refresh(model)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"model_id": str(model_id), "enabled": True},
            tables_written=["llm_models"],
        )
        return model_to_response(model, provider.kind)


async def disable_model(actor: Actor, provider_id: UUID, model_id: UUID) -> ModelResponse:
    """Disable a model, write its audit row, and return it.

    Raises ``NotFoundError`` (HTTP 404) if ``model_id`` doesn't exist or
    belongs to a different provider than ``provider_id``.
    """
    async with session() as db:
        model = await _get_model_scoped_or_404(db, provider_id, model_id)
        provider = await _get_provider_or_404(db, provider_id)
        model.enabled = False
        await db.commit()
        clear_model_cache()
        await db.refresh(model)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"model_id": str(model_id), "enabled": False},
            tables_written=["llm_models"],
        )
        return model_to_response(model, provider.kind)


async def model_delete_impact(provider_id: UUID, model_id: UUID) -> ModelDeleteChainImpact:
    """Dry run: what deleting this model would do to the model chains (issue
    it leaves every chain that holds it). Read by the
    admin remove confirm before it asks; a model a list holds is refused
    with a 409 by ``delete_model`` itself. Raises
    ``NotFoundError`` (404) like ``get_model``."""
    async with session() as db:
        await _get_model_scoped_or_404(db, provider_id, model_id)
        return ModelDeleteChainImpact(
            removed_from_chains=await chains_losing_members(db, [model_id])
        )


async def delete_model(actor: Actor, provider_id: UUID, model_id: UUID) -> ModelDeleteChainImpact:
    """Delete a model and write its audit row.

    Raises ``NotFoundError`` (HTTP 404) if ``model_id`` doesn't exist or
    belongs to a different provider than ``provider_id``. Raises
    ``ConflictError`` (HTTP 409) when the model appears in any model list
    (a persona's, a shared skill's override, a system setting's — directly
    or through a chain) or in any audit history — see
    ``_check_model_delete_blockers``.

    Returns what the delete did to the model chains (the model leaves every
    chain that held it).
    """
    async with session() as db:
        model = await db.get(LlmModel, model_id, with_for_update=True)
        if model is None or model.provider_id != provider_id:
            raise NotFoundError("Model not found")

        blockers = await _check_model_delete_blockers(db, model_id)
        if blockers.has_any():
            raise ConflictError(
                "Cannot delete this model: it is still referenced.",
                detail=blockers.model_dump(mode="json"),
            )

        # A chain no list holds never blocks a model
        # delete — the FK cascade removes the model from every chain; the
        # audit row records which.
        removed_from_chains = await chains_losing_members(db, [model_id])
        try:
            await db.execute(delete(LlmModel).where(LlmModel.id == model_id))
            await db.commit()
        except IntegrityError as e:
            # A list took the model between the check and the delete (the
            # entry FK is RESTRICT): the same 409, re-read.
            await db.rollback()
            if constraint_name(e) not in MODEL_FK_NAMES:
                raise
            blockers = await _check_model_delete_blockers(db, model_id)
            raise ConflictError(
                "Cannot delete this model: it is still referenced.",
                detail=blockers.model_dump(mode="json"),
            ) from e
        clear_model_cache()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.MODEL_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "model_id": str(model_id),
                "provider_id": str(provider_id),
                "removed_from_chains": [r.model_dump(mode="json") for r in removed_from_chains],
            },
            tables_written=["llm_models"]
            + (["model_chain_members"] if removed_from_chains else []),
        )
        return ModelDeleteChainImpact(removed_from_chains=removed_from_chains)
