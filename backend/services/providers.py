"""Service layer for the LLM Providers domain.

Provider CRUD — create / update / rotate-key / enable / disable / delete,
including the ``api_key`` secret paths — was moved here (behavior-preserving)
out of ``backend/api/admin/providers.py``, which is now a thin REST adapter.
Service functions are HTTP-agnostic: they open their own session, raise only
``backend.services.errors.ServiceError`` subclasses, and write their own
``audit_admin_actions`` rows with the exact pre-refactor
``AdminActionType``/payload shapes.

**The Admin Control tool surface still never touches credentials.** Only
``list_provider_summaries`` (non-secret fields, no ``api_key`` anywhere in
``ProviderSummary``) is exposed to the assistant via
``backend/admin_agent/tools/llm_models.py`` — the credential-handling
functions below are called exclusively by the REST admin API, and none of
them ever *returns* key material: ``create_provider`` / ``rotate_provider_key``
accept a raw key, encrypt it into ``llm_provider_credentials`` via
``backend/services/credential_crypto.py``, and hand back only the non-secret
``ProviderResponse``.

**Model-cache invalidation** (see the loud comment in
``backend/providers/registry.py``): every mutating function here calls
``clear_model_cache()`` immediately after its own commit — keeping the
invariant inside the service means no future caller (REST, admin tool, CLI)
can forget it. ``create_provider`` deliberately does NOT clear (a brand-new
provider cannot be cached yet — preserved from the pre-refactor router).
"""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    ProviderKind,
    ThinkingBudgetSupport,
)
from backend.db.models.credentials import LlmProviderCredential
from backend.db.models.governance import AuditEvent
from backend.db.models.providers import LlmModel, LlmProvider
from backend.llm_discovery.discoverer import (
    add_ollama_limits,
    discover_models_detached,
    endpoint_of,
    fetch_models,
)
from backend.llm_discovery.schemas import DiscoveredModel, DiscoveryResult
from backend.providers.canonical_models import lookup_canonical_models
from backend.providers.registry import (
    PROVIDER_KINDS,
    clear_model_cache,
    default_base_url,
)
from backend.providers.thinking_budget import (
    thinking_budget_kind_support,
    thinking_budget_unsupported_reason,
)
from backend.schemas.model_chains import ModelDeleteChainImpact
from backend.schemas.providers import (
    ProviderAssignment,
    ProviderCreate,
    ProviderDeleteBlockers,
    ProviderKindInfo,
    ProviderPatch,
    ProviderResponse,
    ProviderRotateKey,
    ProviderSummary,
)
from backend.services import _llm_discovery
from backend.services._automations_shared import integrity_error_constraint_name
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.credential_crypto import encrypt_column, encrypt_value
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.model_chains import chains_losing_members
from backend.services.model_settings import MODEL_FK_NAMES, models_using
from backend.telemetry.writer import write_admin_action

# `llm_providers.name` is UNIQUE (Postgres' default name for the column-level
# constraint). A violation is a 409, never a 500.
NAME_UNIQUE_CONSTRAINT = "llm_providers_name_key"

# Text fields where a blank value means "unset" (stored NULL).
_NULLABLE_TEXT_FIELDS = ("org_id", "model_discovery_url")


def _name_conflict(name: str) -> ConflictError:
    return ConflictError(f"A provider named {name!r} already exists.")


def _normalise_text_fields(values: dict) -> dict:
    """Normalise whichever provider text fields ``values`` carries, the same
    way on create and update (and the way the admin UI sends them):
    ``name`` trimmed and required non-blank; ``base_url`` trimmed (a blank
    one is resolved by ``_resolve_base_url``); ``org_id``/
    ``model_discovery_url`` trimmed, blank -> NULL. A key absent from
    ``values`` is left absent.

    Raises ``ValidationError`` (422) for a null/blank ``name``
    or a null ``kind``."""
    values = dict(values)
    if "name" in values:
        name = (values["name"] or "").strip()
        if not name:
            raise ValidationError("name must not be blank")
        values["name"] = name
    if "kind" in values and values["kind"] is None:
        raise ValidationError("kind must not be null")
    if "base_url" in values:
        values["base_url"] = (values["base_url"] or "").strip()
    for field in _NULLABLE_TEXT_FIELDS:
        if field in values and values[field] is not None:
            values[field] = values[field].strip() or None
    return values


def _resolve_base_url(kind: ProviderKind, base_url: str) -> str:
    """The Base URL to store for ``kind``: ``base_url`` when non-blank, else
    the kind's SDK default.

    Raises ``ValidationError`` (422) naming the kind when ``base_url`` is
    blank and the kind has no default (``base_url_required``: ollama, vllm,
    litellm, huggingface and the generic openai_compatible)."""
    if base_url:
        return base_url
    default = default_base_url(kind)
    if default is None:
        raise ValidationError(
            f"base_url is required for kind {kind.value!r}: "
            f"{PROVIDER_KINDS[kind].label} has no default Base URL"
        )
    return default


def _patch_values(body: ProviderPatch) -> dict:
    """The fields the client actually SENT (``exclude_unset`` — an omitted
    field is never applied, a field sent as ``null`` is), normalised by
    ``_normalise_text_fields``."""
    return _normalise_text_fields(body.model_dump(exclude_unset=True))


def list_provider_kinds() -> list[ProviderKindInfo]:
    """Every provider kind, in ``ProviderKind`` order, with what
    the admin needs to label it and guide the Base URL field. Read-only, no
    database."""
    kinds = []
    for kind in ProviderKind:
        spec = PROVIDER_KINDS[kind]
        kinds.append(
            ProviderKindInfo(
                kind=kind,
                label=spec.label,
                default_base_url=default_base_url(kind),
                base_url_required=spec.base_url_required,
                base_url_help=spec.help_text,
                org_id_applies=spec.org_id_applies,
                discovery_available=spec.discovery_path is not None,
                discovery_path=spec.discovery_path,
                thinking_budget=thinking_budget_kind_support(kind.value),
                thinking_budget_unsupported_reason=(
                    thinking_budget_unsupported_reason(kind.value, "")
                    if thinking_budget_kind_support(kind.value) is ThinkingBudgetSupport.NEVER
                    else None
                ),
            )
        )
    return kinds


def provider_to_summary(provider: LlmProvider) -> ProviderSummary:
    """Serialize an ``LlmProvider`` ORM row to its non-secret summary shape."""
    return ProviderSummary(
        id=provider.id,
        name=provider.name,
        kind=provider.kind,
        base_url=provider.base_url,
        enabled=provider.enabled,
    )


def provider_to_response(provider: LlmProvider) -> ProviderResponse:
    """Serialize an ``LlmProvider`` ORM row to its full (still non-secret) API shape."""
    return ProviderResponse.model_validate(provider)


async def _get_provider_or_404(db: AsyncSession, provider_id: UUID) -> LlmProvider:
    provider = await db.get(LlmProvider, provider_id)
    if provider is None:
        raise NotFoundError("Provider not found")
    return provider


async def list_provider_summaries() -> list[ProviderSummary]:
    """List every provider's non-secret summary (id, name, base_url, enabled).

    The ONLY provider function on the Admin Control tool surface — see the
    module docstring.
    """
    async with session() as db:
        result = await db.execute(select(LlmProvider))
        return [provider_to_summary(p) for p in result.scalars().all()]


async def list_providers() -> list[ProviderResponse]:
    """List every registered provider."""
    async with session() as db:
        result = await db.execute(select(LlmProvider))
        return [provider_to_response(p) for p in result.scalars().all()]


async def get_provider(provider_id: UUID) -> ProviderResponse:
    """Return a single provider by id. Raises ``NotFoundError`` if missing."""
    async with session() as db:
        provider = await _get_provider_or_404(db, provider_id)
        return provider_to_response(provider)


async def create_provider(actor: Actor, body: ProviderCreate) -> ProviderResponse:
    """Create a provider, encrypt+store its API key, and auto-seed canonical models.

    The raw ``body.api_key`` is pgcrypto-encrypted into
    ``llm_provider_credentials`` and never logged, audited, or returned.

    Text fields are normalised like ``update_provider``'s (trimmed; a blank
    ``name`` raises ``ValidationError``, a blank ``base_url`` takes the
    kind's SDK default or raises ``ValidationError`` for a kind with none, a
    blank ``org_id``/``model_discovery_url`` is stored NULL); a taken name
    raises ``ConflictError``.
    """
    values = _normalise_text_fields(
        body.model_dump(include={"name", "base_url", "org_id", "model_discovery_url"})
    )
    values["base_url"] = _resolve_base_url(body.kind, values["base_url"])
    body = body.model_copy(update=values)
    async with session() as db:
        provider = LlmProvider(
            name=body.name,
            kind=body.kind,
            base_url=body.base_url,
            org_id=body.org_id,
            default_params=body.default_params,
            model_discovery_url=body.model_discovery_url,
        )
        try:
            async with db.begin_nested():
                db.add(provider)
                await db.flush()  # get provider.id before inserting credential
        except IntegrityError as e:
            if integrity_error_constraint_name(e) == NAME_UNIQUE_CONSTRAINT:
                raise _name_conflict(body.name) from e
            raise

        db.add(
            LlmProviderCredential(
                provider_id=provider.id,
                api_key=await encrypt_value(db, body.api_key),
            )
        )

        canonical = lookup_canonical_models(body.kind)
        for cm in canonical:
            db.add(
                LlmModel(
                    id=uuid4(),
                    provider_id=provider.id,
                    model_identifier=cm.model_identifier,
                    display_name=cm.display_name,
                    context_window=cm.context_window,
                    cost_per_1k_input_tokens=cm.cost_per_1k_input_tokens,
                    cost_per_1k_output_tokens=cm.cost_per_1k_output_tokens,
                    enabled=True,
                )
            )

        await db.commit()
        await db.refresh(provider)
        tables = ["llm_providers", "llm_provider_credentials"]
        if canonical:
            tables.append("llm_models")
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "id": str(provider.id),
                "name": body.name,
                "kind": body.kind.value,
                "base_url": body.base_url,
                "auto_seeded_models": len(canonical),
            },
            tables_written=tables,
        )
        return provider_to_response(provider)


async def update_provider(actor: Actor, provider_id: UUID, body: ProviderPatch) -> ProviderResponse:
    """Partially update a provider and write its audit row.

    Applies exactly the fields the client sent — a field sent as ``null``
    clears a nullable column, an omitted field is left alone (see
    ``_patch_values`` for the normalisation and the NOT NULL refusals).

    Changing ``kind`` is allowed: the models are rebuilt with
    the new kind's SDK on their next call — the model cache is cleared
    below, like for every other change. A blank ``base_url`` takes the
    resulting kind's SDK default.

    Raises ``NotFoundError`` if ``provider_id`` doesn't exist,
    ``ValidationError`` (422) for a null/blank ``name``, a null ``kind`` or
    a blank ``base_url`` on a kind with no default, and ``ConflictError``
    (409) if the new ``name`` is already taken.
    """
    values = _patch_values(body)
    async with session() as db:
        provider = await _get_provider_or_404(db, provider_id)
        if "base_url" in values:
            kind = ProviderKind(values.get("kind", provider.kind))
            values["base_url"] = _resolve_base_url(kind, values["base_url"])
        try:
            async with db.begin_nested():
                for field, value in values.items():
                    setattr(provider, field, value)
                await db.flush()
        except IntegrityError as e:
            if integrity_error_constraint_name(e) == NAME_UNIQUE_CONSTRAINT:
                raise _name_conflict(str(values.get("name"))) from e
            raise
        await db.commit()
        clear_model_cache()
        await db.refresh(provider)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"id": str(provider_id), **values},
            tables_written=["llm_providers"],
        )
        return provider_to_response(provider)


async def rotate_provider_key(
    actor: Actor, provider_id: UUID, body: ProviderRotateKey
) -> ProviderResponse:
    """Re-encrypt the provider's API key under the new raw ``body.api_key``.

    Raises ``NotFoundError`` if ``provider_id`` doesn't exist. The key is
    never logged, audited, or returned.
    """
    async with session() as db:
        provider = await _get_provider_or_404(db, provider_id)
        await db.execute(
            update(LlmProviderCredential)
            .where(LlmProviderCredential.provider_id == provider_id)
            .values(api_key=encrypt_column(body.api_key), rotated_at=func.now())
        )
        await db.commit()
        clear_model_cache()
        await db.refresh(provider)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"provider_id": str(provider_id), "action": "rotate_key"},
            tables_written=["llm_provider_credentials"],
        )
        return provider_to_response(provider)


async def _set_provider_enabled(actor: Actor, provider_id: UUID, enabled: bool) -> ProviderResponse:
    async with session() as db:
        provider = await _get_provider_or_404(db, provider_id)
        provider.enabled = enabled
        await db.commit()
        clear_model_cache()
        await db.refresh(provider)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"provider_id": str(provider_id), "enabled": enabled},
            tables_written=["llm_providers"],
        )
        return provider_to_response(provider)


async def enable_provider(actor: Actor, provider_id: UUID) -> ProviderResponse:
    """Enable a provider. Raises ``NotFoundError`` if missing."""
    return await _set_provider_enabled(actor, provider_id, True)


async def disable_provider(actor: Actor, provider_id: UUID) -> ProviderResponse:
    """Disable a provider. Raises ``NotFoundError`` if missing."""
    return await _set_provider_enabled(actor, provider_id, False)


async def _check_delete_blockers(db: AsyncSession, provider_id: UUID) -> ProviderDeleteBlockers:
    model_ids_result = await db.execute(
        select(LlmModel.id).where(LlmModel.provider_id == provider_id)
    )
    model_ids = [row[0] for row in model_ids_result]

    if not model_ids:
        return ProviderDeleteBlockers(
            audit_history=False,
            system_assignments=[],
            persona_assignments=[],
            skill_assignments=[],
        )

    audit_q = await db.execute(
        select(
            exists().where(
                AuditEvent.supervisor_model_id.in_(model_ids)
                | AuditEvent.subagent_model_id.in_(model_ids)
            )
        )
    )
    has_audit = bool(audit_q.scalar())

    # A model any model list holds — directly or
    # through a chain the list holds — blocks the delete
    # (``model_settings.models_using`` owns the lookup).
    users = await models_using(db, model_ids)
    system_assignments = [u.setting.value for u in users if u.kind == "system" and u.setting]
    persona_assignments = [
        ProviderAssignment(id=u.id, name=u.name, via_chain=u.via_chain)
        for u in users
        if u.kind in ("persona", "persona_check") and u.id
    ]
    skill_assignments = [
        ProviderAssignment(id=u.id, name=u.name, via_chain=u.via_chain)
        for u in users
        if u.kind == "skill" and u.id
    ]

    return ProviderDeleteBlockers(
        audit_history=has_audit,
        system_assignments=system_assignments,
        persona_assignments=persona_assignments,
        skill_assignments=skill_assignments,
    )


async def _provider_delete_impact(db: AsyncSession, provider_id: UUID) -> ModelDeleteChainImpact:
    """What the provider's models leaving every chain does (a model a list holds blocks the delete
    before this)."""
    model_ids = (
        (await db.execute(select(LlmModel.id).where(LlmModel.provider_id == provider_id)))
        .scalars()
        .all()
    )
    return ModelDeleteChainImpact(removed_from_chains=await chains_losing_members(db, model_ids))


async def provider_delete_impact(provider_id: UUID) -> ModelDeleteChainImpact:
    """Dry run: what deleting this provider — with all its models — would do
    to the model chains. Read by the admin remove
    confirm before it asks. Raises ``NotFoundError`` (404)."""
    async with session() as db:
        await _get_provider_or_404(db, provider_id)
        return await _provider_delete_impact(db, provider_id)


async def delete_provider(actor: Actor, provider_id: UUID) -> ModelDeleteChainImpact:
    """Delete a provider, its credential row, and its models, then audit.

    Raises ``NotFoundError`` if ``provider_id`` doesn't exist. Raises
    ``ConflictError`` (with a structured ``ProviderDeleteBlockers``
    ``detail``) when any of the provider's models appears in a model list
    (a persona's, a shared skill's override or a system setting's — directly
    or through a chain) or in audit history — see
    ``_check_delete_blockers``.
    """
    async with session() as db:
        provider = await db.get(LlmProvider, provider_id, with_for_update=True)
        if provider is None:
            raise NotFoundError("Provider not found")

        blockers = await _check_delete_blockers(db, provider_id)
        if blockers.has_any():
            raise ConflictError(
                "Cannot delete this provider: it is still referenced.",
                detail=blockers.model_dump(mode="json"),
            )

        provider_name = provider.name
        # The provider's models leave every chain by
        # FK cascade; the audit row records which.
        impact = await _provider_delete_impact(db, provider_id)
        await db.execute(
            delete(LlmProviderCredential).where(LlmProviderCredential.provider_id == provider_id)
        )
        try:
            await db.execute(delete(LlmModel).where(LlmModel.provider_id == provider_id))
            await db.execute(delete(LlmProvider).where(LlmProvider.id == provider_id))
            await db.commit()
        except IntegrityError as e:
            # A list took one of the models between the check and the delete
            # (the entry FK is RESTRICT): the same 409, re-read.
            await db.rollback()
            if integrity_error_constraint_name(e) not in MODEL_FK_NAMES:
                raise
            blockers = await _check_delete_blockers(db, provider_id)
            raise ConflictError(
                "Cannot delete this provider: it is still referenced.",
                detail=blockers.model_dump(mode="json"),
            ) from e
        clear_model_cache()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.PROVIDER_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "provider_id": str(provider_id),
                "name": provider_name,
                "removed_from_chains": [
                    r.model_dump(mode="json") for r in impact.removed_from_chains
                ],
            },
            tables_written=["llm_providers", "llm_models", "llm_provider_credentials"]
            + (["model_chain_members"] if impact.removed_from_chains else []),
        )
        return impact


async def discover_provider_models(provider_id: UUID) -> DiscoveryResult:
    """Run live model discovery against one provider's model-list endpoint.

    Read-only from the DB's perspective (no commit, no cache clear).
    Raises ``NotFoundError`` if ``provider_id`` doesn't exist.
    """
    async with session() as db:
        provider = await _get_provider_or_404(db, provider_id)
        endpoint = endpoint_of(provider)
        row = await _llm_discovery.get_decrypted_credential(db, provider_id)
        api_key = row.api_key if row is not None else None
        existing_ids = await _llm_discovery.existing_model_identifiers(db, provider_id)
    # The session is closed: the (paginated) fetch holds no connection.
    return await discover_models_detached(endpoint, api_key, existing_ids)


async def discover_one_model_limits(provider_id: UUID, model_identifier: str) -> DiscoveredModel:
    """The limits for ONE model the admin picked in the Add-model dropdown
    — what the form pre-fills. For Ollama this makes the one
    ``/api/show`` call. The DB session is closed before any network call.
    Raises ``NotFoundError`` if the provider does not exist or no longer lists
    the model; ``ValidationError`` (502) when its list cannot be read."""
    async with session() as db:
        provider = await _get_provider_or_404(db, provider_id)
        endpoint = endpoint_of(provider)
        row = await _llm_discovery.get_decrypted_credential(db, provider_id)
        api_key = row.api_key if row is not None else None
    if api_key is None:
        raise ValidationError("No credentials on this provider", status_code=409)
    result = await fetch_models(endpoint, api_key)
    if result.models is None:
        msg = result.error.message if result.error else "Model list unavailable"
        raise ValidationError(f"Could not read the provider's model list: {msg}", status_code=502)
    match = next((m for m in result.models if m.id == model_identifier), None)
    if match is None:
        raise NotFoundError("The provider does not list this model")
    (out,) = await add_ollama_limits(endpoint, api_key or None, [match])
    return out
