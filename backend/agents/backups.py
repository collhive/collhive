"""Building a run's model list — the fallback engine's input (the whole setting).

A model setting is ONE ordered list (``backend.services.model_settings``):
``expand`` turns it into its ordered models (chains expanded, each model
once, no cap), and this module builds each into a ``Backup`` the fallback
wrappers in ``backend.agents.llm`` walk: a usable one carries its built
model, an unusable one its ``skip_reason`` (the model or its
provider is disabled, or the model cannot be built).

The run starts on the FIRST USABLE model of that expansion and the models
after it are the backups (``ResolvedModels``); the models before it —
skipped because they are unusable — travel on the backup list as
``BackupList.leading_skips`` so the engine still traces each skip
(``llm_fallback_skipped``) before the first call. ``readable_by`` marks the
backups that cannot read a turn's attachments, per model.

Every model role calls these: the persona / skill run
(``resolve_persona_skill_models``), the Supervisor, the guard, the Admin
Assistant and the title generator (``resolve_system_models``), and
automation AI steps (through the persona run).

``resolve`` is the caller's own ``resolve_model`` — passed, never imported
here, so a test that patches ``resolve_model`` where its caller imports it
patches the backups too.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID

from backend.agents.llm import (
    SKIP_MODEL_DISABLED,
    SKIP_PROVIDER_DISABLED,
    SKIP_UNAVAILABLE,
    Backup,
    BackupList,
)
from backend.db.constants import SystemModelSetting
from backend.providers.registry import ModelNotFoundError, ModelUnavailableError
from backend.services import model_settings
from backend.services._model_modalities import modalities_read

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import Skill
    from backend.db.models.personas import Persona
    from backend.schemas.model_settings import ModelListEntry

logger = logging.getLogger(__name__)

Resolve = Callable[[UUID, "AsyncSession"], Awaitable[Any]]

_SKIP_FOR = {
    "model_disabled": SKIP_MODEL_DISABLED,
    "provider_disabled": SKIP_PROVIDER_DISABLED,
}


class ResolvedModels(NamedTuple):
    """A model list resolved for a run: the first usable model (built), its
    id, and the models after it as ``backups`` (the models before it, skipped
    as unusable, ride on ``backups.leading_skips``)."""

    model: Any
    backups: BackupList
    model_id: UUID


async def _build_all(
    db: AsyncSession, entries: Sequence[ModelListEntry], *, resolve: Resolve
) -> list[Backup]:
    """Every model of the expanded list, built or marked skipped, in order."""
    out: list[Backup] = []
    for entry in await model_settings.expand(db, entries):
        name = entry.display_name or str(entry.model_id)
        reason = entry.unusable_reason
        if reason is not None:
            out.append(
                Backup(
                    name=name,
                    model_id=entry.model_id,
                    via_chain=entry.via_chain_name,
                    skip_reason=_SKIP_FOR[reason],
                    display_name=name,
                )
            )
            continue
        try:
            model = await resolve(entry.model_id, db)
        except (ModelNotFoundError, ModelUnavailableError) as exc:
            logger.warning("Model %r cannot be built — it will be skipped: %s", name, exc)
            out.append(
                Backup(
                    name=name,
                    model_id=entry.model_id,
                    via_chain=entry.via_chain_name,
                    skip_reason=SKIP_UNAVAILABLE,
                    display_name=name,
                )
            )
            continue
        out.append(
            Backup(
                name=getattr(model, "model_name", name),
                model=model,
                model_id=entry.model_id,
                via_chain=entry.via_chain_name,
                modalities=entry.modalities,
                display_name=name,
            )
        )
    return out


async def resolve_entries(
    db: AsyncSession, entries: Sequence[ModelListEntry], *, resolve: Resolve
) -> ResolvedModels | None:
    """*entries* resolved for a run: ``None`` when the list expands to no
    model (empty — the setting is unset); ``ModelUnavailableError`` when it
    has models but none is usable (naming why each was skipped); else the
    first usable model with the rest as its backups."""
    built = await _build_all(db, entries, resolve=resolve)
    if not built:
        return None
    first = next((i for i, b in enumerate(built) if b.usable), None)
    if first is None:
        raise ModelUnavailableError(
            "No model in the list is usable: "
            + "; ".join(f"{b.display_name or b.name} ({b.skip_reason})" for b in built)
        )
    chosen = built[first]
    assert chosen.model is not None and chosen.model_id is not None
    return ResolvedModels(
        chosen.model, BackupList(built[first + 1 :], leading_skips=built[:first]), chosen.model_id
    )


async def resolve_model_list(
    db: AsyncSession, owner: model_settings.SettingOwner, *, resolve: Resolve
) -> ResolvedModels | None:
    """*owner*'s list resolved for a run (``resolve_entries``)."""
    return await resolve_entries(db, await model_settings.load_list(db, owner), resolve=resolve)


async def resolve_system_models(
    db: AsyncSession, setting: SystemModelSetting, *, resolve: Resolve
) -> ResolvedModels | None:
    """A ``system_config`` setting's list resolved for a run (Supervisor,
    Admin Assistant, title generator, guard)."""
    return await resolve_model_list(
        db, model_settings.SettingOwner.system(setting), resolve=resolve
    )


async def require_admin_agent_models(db: AsyncSession, *, resolve: Resolve) -> ResolvedModels:
    """The Admin Assistant's list resolved for a run. Raises ``ValueError``
    (NOT a ``backend.services.errors.ServiceError``) with the exact message
    "Studio Assistant model is not configured in system_config" when the list is
    empty — every caller (``skill_description``, the two wrapper-discovery
    entry points, the agent itself) already catches ``ValueError`` by type
    to translate it into its own 400. ``resolve`` is the caller's own
    ``resolve_model`` (tests patch it where each caller imports it)."""
    resolved = await resolve_system_models(db, SystemModelSetting.ADMIN_AGENT, resolve=resolve)
    if resolved is None:
        raise ValueError("Studio Assistant model is not configured in system_config")
    return resolved


async def resolve_persona_skill_models(
    db: AsyncSession, persona: Persona, skill: Skill | None, *, resolve: Resolve
) -> ResolvedModels | None:
    """A persona-scoped run's list resolved: the
    invoked skill's own list when it has one, else the persona's — an EMPTY
    skill list means "the offering persona's list"."""
    owner = await model_settings.effective_owner(db, persona.id, skill.id if skill else None)
    return await resolve_model_list(db, owner, resolve=resolve)


def readable_by(backups: Sequence[Backup], media_types: list[str]) -> list[Backup]:
    """*backups* with each usable one that cannot read *media_types* marked
    skipped (``attachments_unreadable``) — per model, from the
    modalities the expansion already read (no query)."""
    return BackupList(
        [
            b.unreadable() if b.usable and not modalities_read(b.modalities, media_types) else b
            for b in backups
        ],
        leading_skips=getattr(backups, "leading_skips", ()),
    )


def image_readers(backups: Sequence[Backup]) -> list[tuple[Any, bool]]:
    """``(model, reads images)`` for every usable backup — the tool loop's
    image feed — from the expansion's modalities (no query)."""
    return [(b.model, modalities_read(b.modalities, ["image/png"])) for b in backups if b.usable]
