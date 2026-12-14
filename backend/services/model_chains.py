"""Model chains — admin CRUD, member validation and the in-use check


A chain is a named, ordered list of models (Admin → Providers → Chains). It
holds models only, never other chains. An entry of any
model setting's list may name a chain; ``backend.services.
model_settings`` expands it to its members, in order. This module is the
ONE owner of chain logic (the reuse requirement): the REST adapter
(``backend/api/admin/model_chains.py``) and the Admin Control
tools both call it, so both entry paths write identical rows and identical
audit rows.

Rules decided here:

- **Names** are unique ignoring case and surrounding whitespace; the SELECT
  pre-check is the primary gate, ``ix_model_chains_name_lower_unique`` the
  race backstop, both surfacing as ``ConflictError`` (409). A blank name is
  a ``ValidationError`` (422).
- **Members are written whole** — ``set_chain_members`` replaces the
  ordered list. At least one member; every model must exist; a model may
  appear once per chain (the ``(chain_id, model_id)`` key — a repeat in one
  request is a 422 before it reaches the database; a model deleted between
  validation and the insert is a 422 too). Writing the same list again is a
  no-op with no audit row, like a same-name rename. Disabled models are
  accepted: a chain is a definition, and a disabled member is skipped at
  runtime and flagged on read (below), never refused at write time.
- **Positions are contiguous on read** (0, 1, 2 … in stored order): the
  stored ones can have gaps after a model delete, and no reader should see
  them.
- **Unusable members are flagged** on every read (``members[].usable``,
  ``unusable_reason``): ``model_disabled`` when the model's own flag is off,
  else ``provider_disabled`` when its provider's is.
- **Deleting a chain in use is refused** (409, ``ModelChainDeleteBlockers``
  naming every setting that uses it). What "uses" means is a registry of
  finders, one per owner kind (``register_chain_usage_finder``):
  ``backend.services.model_settings`` registers one per backup-list table
  (persona, skill, system setting), each naming the
  table it reads so a test can prove every FK to ``model_chains.id`` has a
  finder. Those FKs are ``ON DELETE RESTRICT``: a backup entry written
  between the check and the delete fails the delete with an FK violation,
  which is answered with the same 409 (the usages read again).
- **Deleting a model removes it from every chain** (FK ``ON DELETE
  CASCADE`` on ``model_chain_members.model_id``).
  ``chains_losing_members`` is the one owner of "which chains lose a member,
  which are left empty": the model and provider delete-impact dry runs (what
  the admin remove confirms show beforehand), the delete audit rows and the
  Admin Assistant's ``delete_model`` result all read it.
  A chain can be left empty that way — it then expands to nothing, and the
  Chains tab says so.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from backend.db.constants import AdminActionStatus, AdminActionType
from backend.db.models.providers import LlmModel, LlmProvider, ModelChain
from backend.db.models.providers import ModelChainMember as ModelChainMemberRow
from backend.schemas.model_chains import (
    ModelChainCreate,
    ModelChainDeleteBlockers,
    ModelChainMember,
    ModelChainRemoval,
    ModelChainResponse,
    ModelChainUsage,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NAME_UNIQUE_INDEX = "ix_model_chains_name_lower_unique"
MEMBER_MODEL_FK = "model_chain_members_model_id_fkey"
_TABLES = ["model_chains", "model_chain_members"]

# ---------------------------------------------------------------------------
# The in-use registry
# ---------------------------------------------------------------------------

#: A finder answers "which settings of my owner kind use this chain?" inside
#: the caller's session. One per owner kind; ``backend.services.
#: model_settings`` registers them (one per backup-list table).
ChainUsageFinder = Callable[["AsyncSession", UUID], Awaitable[list[ModelChainUsage]]]

_USAGE_FINDERS: dict[str, ChainUsageFinder] = {}
#: The table each finder reads (owner kind -> table name): the FK-coverage
#: test checks every FK to ``model_chains.id`` against it.
_USAGE_FINDER_TABLES: dict[str, str] = {}


def register_chain_usage_finder(
    kind: str, finder: ChainUsageFinder, *, table: str
) -> ChainUsageFinder:
    """Register *finder* as the usage finder for owner *kind*, reading
    *table* (replacing any earlier one for that kind, so a module re-import
    is harmless). Returns the finder."""
    _USAGE_FINDERS[kind] = finder
    _USAGE_FINDER_TABLES[kind] = table
    return finder


def _ensure_finders_registered() -> None:
    """The finders register when ``backend.services.model_settings`` is
    imported; import it here so a chain delete never runs with an empty
    registry, whatever imported this module first. (Imported lazily: that
    module imports this one.)"""
    import backend.services.model_settings  # noqa: F401, PLC0415


async def _find_usages(db: AsyncSession, chain_id: UUID) -> list[ModelChainUsage]:
    _ensure_finders_registered()
    usages: list[ModelChainUsage] = []
    for kind in sorted(_USAGE_FINDERS):
        usages.extend(await _USAGE_FINDERS[kind](db, chain_id))
    return usages


def _in_use_conflict(name: str, usages: list[ModelChainUsage]) -> ConflictError:
    return ConflictError(
        f"Cannot delete the chain {name!r}: it is still used.",
        detail=ModelChainDeleteBlockers(usages=usages).model_dump(mode="json"),
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def constraint_name(exc: IntegrityError) -> str | None:
    """The violated constraint's name (``_automations_shared.
    integrity_error_constraint_name``), imported lazily: that module pulls
    in the automations engine and through it ``backend.agents.groups.base``,
    which itself imports ``backend.services.model_settings`` (and so this
    module) — a top-level import here would be circular."""
    from backend.services._automations_shared import (  # noqa: PLC0415
        integrity_error_constraint_name,
    )

    return integrity_error_constraint_name(exc)


def _clean_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise ValidationError("name must not be blank")
    return name


def _name_conflict(name: str) -> ConflictError:
    return ConflictError(
        f"A model chain named {name!r} already exists — chain names must be unique, "
        "regardless of letter case."
    )


async def _check_name_free(db: AsyncSession, name: str, *, exclude_id: UUID | None) -> None:
    stmt = select(ModelChain.name).where(
        func.lower(func.btrim(ModelChain.name)) == func.lower(func.btrim(name))
    )
    if exclude_id is not None:
        stmt = stmt.where(ModelChain.id != exclude_id)
    existing = (await db.execute(stmt)).scalars().first()
    if existing is not None:
        raise _name_conflict(existing)


async def _validate_members(db: AsyncSession, model_ids: list[UUID]) -> None:
    if not model_ids:
        raise ValidationError("A chain needs at least one model.")
    if len(set(model_ids)) != len(model_ids):
        raise ValidationError("A model may appear only once in a chain.")
    found = set(
        (await db.execute(select(LlmModel.id).where(LlmModel.id.in_(model_ids)))).scalars().all()
    )
    missing = [str(m) for m in model_ids if m not in found]
    if missing:
        raise ValidationError(f"Unknown model id(s): {missing}")


async def _replace_members(db: AsyncSession, chain_id: UUID, model_ids: list[UUID]) -> None:
    """Replace the chain's members, in order. A model deleted between
    ``_validate_members`` and this insert (the FK fails) is the same 422 as
    an unknown model, never a 500."""
    try:
        async with db.begin_nested():
            await db.execute(
                delete(ModelChainMemberRow).where(ModelChainMemberRow.chain_id == chain_id)
            )
            await db.flush()
            db.add_all(
                ModelChainMemberRow(chain_id=chain_id, model_id=model_id, position=position)
                for position, model_id in enumerate(model_ids)
            )
            await db.flush()
    except IntegrityError as e:
        if constraint_name(e) == MEMBER_MODEL_FK:
            raise ValidationError(
                "A chosen model no longer exists (it was deleted meanwhile) — "
                "reload and pick again."
            ) from e
        raise


async def _members_by_chain(
    db: AsyncSession, chain_ids: Iterable[UUID]
) -> dict[UUID, list[ModelChainMember]]:
    ids = list(chain_ids)
    out: dict[UUID, list[ModelChainMember]] = {cid: [] for cid in ids}
    if not ids:
        return out
    rows = await db.execute(
        select(
            ModelChainMemberRow.chain_id,
            ModelChainMemberRow.position,
            LlmModel.id,
            LlmModel.display_name,
            LlmModel.enabled,
            LlmProvider.id,
            LlmProvider.name,
            LlmProvider.enabled,
        )
        .join(LlmModel, LlmModel.id == ModelChainMemberRow.model_id)
        .join(LlmProvider, LlmProvider.id == LlmModel.provider_id)
        .where(ModelChainMemberRow.chain_id.in_(ids))
        .order_by(ModelChainMemberRow.chain_id, ModelChainMemberRow.position)
    )
    for (
        chain_id,
        _stored_position,
        model_id,
        display_name,
        model_enabled,
        provider_id,
        provider_name,
        provider_enabled,
    ) in rows.all():
        reason = (
            "model_disabled"
            if not model_enabled
            else "provider_disabled"
            if not provider_enabled
            else None
        )
        # Contiguous, in stored order — the stored positions may have gaps
        # after a model delete.
        out[chain_id].append(
            ModelChainMember(
                model_id=model_id,
                position=len(out[chain_id]),
                display_name=display_name,
                provider_id=provider_id,
                provider_name=provider_name,
                usable=reason is None,
                unusable_reason=reason,
            )
        )
    return out


def _response(chain: ModelChain, members: list[ModelChainMember]) -> ModelChainResponse:
    return ModelChainResponse(
        id=chain.id,
        name=chain.name,
        members=members,
        created_at=chain.created_at,
        updated_at=chain.updated_at,
    )


async def _load(db: AsyncSession, chain_id: UUID, *, for_update: bool = False) -> ModelChain:
    stmt = (
        select(ModelChain)
        .where(ModelChain.id == chain_id)
        .execution_options(populate_existing=True)
    )
    if for_update:
        stmt = stmt.with_for_update()
    chain = (await db.execute(stmt)).scalar_one_or_none()
    if chain is None:
        raise NotFoundError("Model chain not found")
    return chain


async def _read(db: AsyncSession, chain_id: UUID) -> ModelChainResponse:
    chain = await _load(db, chain_id)
    return _response(chain, (await _members_by_chain(db, [chain_id]))[chain_id])


async def chains_losing_members(
    db: AsyncSession, model_ids: Iterable[UUID]
) -> list[ModelChainRemoval]:
    """The chains that hold any of *model_ids*, by name — what deleting
    those models does to the chains (the FK cascade
    removes the members). ``left_empty`` is true when every member of the
    chain is among them. The ONE owner of this answer: the delete-impact dry
    runs, the delete audit rows and the Admin Assistant's ``delete_model``
    result all read it."""
    ids = set(model_ids)
    if not ids:
        return []
    hit = (
        select(ModelChainMemberRow.chain_id)
        .where(ModelChainMemberRow.model_id.in_(ids))
        .distinct()
        .scalar_subquery()
    )
    rows = await db.execute(
        select(ModelChain.id, ModelChain.name, ModelChainMemberRow.model_id)
        .join(ModelChainMemberRow, ModelChainMemberRow.chain_id == ModelChain.id)
        .where(ModelChain.id.in_(hit))
        .order_by(ModelChain.name, ModelChain.id)
    )
    chains: dict[UUID, ModelChainRemoval] = {}
    for chain_id, name, model_id in rows.all():
        entry = chains.setdefault(
            chain_id, ModelChainRemoval(id=chain_id, name=name, left_empty=True)
        )
        if model_id not in ids:
            entry.left_empty = False
    return list(chains.values())


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def list_model_chains() -> list[ModelChainResponse]:
    """Every chain, by name, with its members in order and each member's
    usable flag. Two statements regardless of the chain count."""
    async with session() as db:
        chains = list(
            (await db.execute(select(ModelChain).order_by(ModelChain.name, ModelChain.id)))
            .scalars()
            .all()
        )
        members = await _members_by_chain(db, [c.id for c in chains])
        return [_response(c, members[c.id]) for c in chains]


async def get_model_chain(chain_id: UUID) -> ModelChainResponse:
    """One chain with its members. Raises ``NotFoundError`` (404)."""
    async with session() as db:
        return await _read(db, chain_id)


async def create_model_chain(actor: Actor, body: ModelChainCreate) -> ModelChainResponse:
    """Create a chain with its ordered members and audit it. Raises
    ``ValidationError`` (422) on a blank name, no members, a repeated model
    or an unknown model; ``ConflictError`` (409) on a taken name."""
    name = _clean_name(body.name)
    model_ids = list(body.model_ids)
    async with session() as db:
        await _check_name_free(db, name, exclude_id=None)
        await _validate_members(db, model_ids)
        chain = ModelChain(name=name)
        try:
            async with db.begin_nested():
                db.add(chain)
                await db.flush()
                await _replace_members(db, chain.id, model_ids)
        except IntegrityError as e:
            if constraint_name(e) == NAME_UNIQUE_INDEX:
                raise _name_conflict(name) from e
            raise
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.MODEL_CHAIN_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "chain_id": str(chain.id),
                "name": name,
                "model_ids": [str(m) for m in model_ids],
            },
            tables_written=_TABLES,
        )
        return await _read(db, chain.id)


async def rename_model_chain(actor: Actor, chain_id: UUID, name: str) -> ModelChainResponse:
    """Rename a chain and audit it (a same-name rename writes nothing).
    Raises ``NotFoundError`` (404), ``ValidationError`` (422) on a blank
    name, ``ConflictError`` (409) on a taken name."""
    name = _clean_name(name)
    async with session() as db:
        chain = await _load(db, chain_id, for_update=True)
        previous = chain.name
        if previous == name:
            return await _read(db, chain_id)
        await _check_name_free(db, name, exclude_id=chain_id)
        try:
            async with db.begin_nested():
                await db.execute(
                    update(ModelChain)
                    .where(ModelChain.id == chain_id)
                    .values(name=name, updated_at=func.now())
                )
        except IntegrityError as e:
            if constraint_name(e) == NAME_UNIQUE_INDEX:
                raise _name_conflict(name) from e
            raise
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.MODEL_CHAIN_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"chain_id": str(chain_id), "name": name, "previous_name": previous},
            tables_written=["model_chains"],
        )
        return await _read(db, chain_id)


async def set_model_chain_members(
    actor: Actor, chain_id: UUID, model_ids: list[UUID]
) -> ModelChainResponse:
    """Replace a chain's ordered member list and audit it. Raises
    ``NotFoundError`` (404), ``ValidationError`` (422) as
    ``create_model_chain``."""
    model_ids = list(model_ids)
    async with session() as db:
        await _load(db, chain_id, for_update=True)
        await _validate_members(db, model_ids)
        previous = [
            str(m)
            for m in (
                await db.execute(
                    select(ModelChainMemberRow.model_id)
                    .where(ModelChainMemberRow.chain_id == chain_id)
                    .order_by(ModelChainMemberRow.position)
                )
            )
            .scalars()
            .all()
        ]
        if previous == [str(m) for m in model_ids]:
            # The same list in the same order: nothing changes, no audit row
            # (like a same-name rename).
            return await _read(db, chain_id)
        await _replace_members(db, chain_id, model_ids)
        await db.execute(
            update(ModelChain).where(ModelChain.id == chain_id).values(updated_at=func.now())
        )
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.MODEL_CHAIN_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "chain_id": str(chain_id),
                "model_ids": [str(m) for m in model_ids],
                "previous_model_ids": previous,
            },
            tables_written=_TABLES,
        )
        return await _read(db, chain_id)


async def delete_model_chain(actor: Actor, chain_id: UUID) -> None:
    """Delete a chain (its members cascade) and audit it. Raises
    ``NotFoundError`` (404), or ``ConflictError`` (409) with a
    ``ModelChainDeleteBlockers`` detail when any setting uses the chain."""
    async with session() as db:
        chain = await _load(db, chain_id, for_update=True)
        name = chain.name
        usages = await _find_usages(db, chain_id)
        if usages:
            raise _in_use_conflict(name, usages)
        try:
            async with db.begin_nested():
                await db.execute(delete(ModelChain).where(ModelChain.id == chain_id))
        except IntegrityError as e:
            # The RESTRICT backstop: a model list took the chain between
            # the check above and the delete — the same 409, read again.
            from backend.services.model_settings import CHAIN_FK_NAMES  # noqa: PLC0415

            if constraint_name(e) in CHAIN_FK_NAMES:
                raise _in_use_conflict(name, await _find_usages(db, chain_id)) from e
            raise
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.MODEL_CHAIN_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"chain_id": str(chain_id), "name": name},
            tables_written=_TABLES,
        )
