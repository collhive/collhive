"""Model settings — the ONE owner of every ordered model list
(the reuse requirement; the whole setting).

Nine settings share this shape: the Supervisor, the Admin Assistant, the
title generator, the chat-policy guard, the conversation summary and the prompt
improvement (``system_config``), each persona, each persona's Answer check list (the
only list that may be empty: empty means no check is offered)
and each skill's model override. A setting is ONE ordered list — each entry
a model or a chain — stored in one table per owner kind
(``backend/db/models/model_settings.py``); entry 1 is the first choice.
Every owner's service calls this module and none re-implements any of it:

- ``validate`` — the rules every setting obeys: the models and chains
  exist; an entry appears at most once; a setting that must have a model (a
  persona) is not empty. Disabled models and chains holding them are
  accepted (a setting is a definition: an unusable entry is skipped at
  runtime).
- ``persist`` / ``load_list`` / ``load_lists_many`` — write (whole list,
  replace; only a ``validate``d list, under the list's advisory lock) and
  read any owner's list; the batched read is one statement for a listing.
- ``expand`` — the ordered attempt list a runtime walks: chains expanded
  to their members in member order, each model kept once (the first
  occurrence wins), NO cap, with each model's
  provenance (``via_chain``), name and enabled flags for the engine's
  skip-and-trace (``backend.agents.backups.resolve_model_list``).
- ``first_usable_model`` — code that needs ONE model (a readiness check, a
  capability check, the guard's fallback to the turn's persona model) reads
  the first enabled model of the expanded list through this one helper
  instead of each re-expanding.
- ``models_using`` — which lists a model appears in, directly or through a
  chain: the model and provider delete blockers.
- One chain-usage finder per entry table, registered with
  ``backend.services.model_chains`` at import, so a chain in use refuses
  its delete (409) naming the persona, skill or system setting.

Functions here take the caller's open ``db`` — they run inside the owning
service's own transaction (a persona create writes its row and its list
atomically) or mid-turn on the turn's session.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from backend.constants import BACKUP_LIST_LOCK_CLASS
from backend.db.constants import SystemModelSetting
from backend.db.models.configuration import Skill
from backend.db.models.model_settings import (
    PersonaCheckModelEntry,
    PersonaModelEntry,
    SkillModelEntry,
    SystemModelEntry,
)
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider, ModelChain, ModelChainMember
from backend.schemas.model_chains import ModelChainUsage
from backend.schemas.model_settings import (
    ModelListChainEntry,
    ModelListEntry,
    ModelListModelEntry,
    ModelSettingError,
    ModelSettingErrorCode,
    ModelSettingOwnerKind,
)
from backend.services._persona_scope import skill_is_shared
from backend.services.errors import ValidationError
from backend.services.model_chains import constraint_name, register_chain_usage_finder

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: How a system setting is named to an admin (a refused chain delete, a
#: model delete's blockers).
SYSTEM_SETTING_LABELS: dict[SystemModelSetting, str] = {
    SystemModelSetting.SUPERVISOR: "Supervisor",
    SystemModelSetting.ADMIN_AGENT: "Studio Assistant",
    SystemModelSetting.TITLE_GENERATOR: "Title generator",
    SystemModelSetting.GUARD: "Chat-policy guard",
    SystemModelSetting.SUMMARY: "Conversation summary",
    SystemModelSetting.PROMPT_IMPROVEMENT: "Prompt improvement",
}


# ---------------------------------------------------------------------------
# Owners
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SettingOwner:
    """Whose list: a persona, a persona's Answer check list, a skill (its
    model override), or one ``system_config`` setting. Build with
    ``persona`` / ``persona_check`` / ``skill`` / ``system``."""

    kind: ModelSettingOwnerKind
    key: UUID | SystemModelSetting

    @classmethod
    def persona(cls, persona_id: UUID) -> SettingOwner:
        return cls("persona", persona_id)

    @classmethod
    def persona_check(cls, persona_id: UUID) -> SettingOwner:
        return cls("persona_check", persona_id)

    @classmethod
    def skill(cls, skill_id: UUID) -> SettingOwner:
        return cls("skill", skill_id)

    @classmethod
    def system(cls, setting: SystemModelSetting) -> SettingOwner:
        return cls("system", SystemModelSetting(setting))


@dataclass(frozen=True)
class _Table:
    row: Any  # the ORM class
    owner_column: str
    chain_fk: str  # the chain FK's constraint name (the RESTRICT backstop)
    model_fk: str


_TABLES: dict[ModelSettingOwnerKind, _Table] = {
    "persona": _Table(
        PersonaModelEntry,
        "persona_id",
        "persona_model_entries_chain_id_fkey",
        "persona_model_entries_model_id_fkey",
    ),
    "persona_check": _Table(
        PersonaCheckModelEntry,
        "persona_id",
        "persona_check_model_entries_chain_id_fkey",
        "persona_check_model_entries_model_id_fkey",
    ),
    "skill": _Table(
        SkillModelEntry,
        "skill_id",
        "skill_model_entries_chain_id_fkey",
        "skill_model_entries_model_id_fkey",
    ),
    "system": _Table(
        SystemModelEntry,
        "setting",
        "system_model_entries_chain_id_fkey",
        "system_model_entries_model_id_fkey",
    ),
}

#: Every entry table's chain FK — what a chain delete's RESTRICT race
#: surfaces as (``backend.services.model_chains.delete_model_chain``).
CHAIN_FK_NAMES: frozenset[str] = frozenset(t.chain_fk for t in _TABLES.values())
#: Every entry table's model FK — what a model delete's RESTRICT race
#: surfaces as (``backend.services.llm_models.delete_model``).
MODEL_FK_NAMES: frozenset[str] = frozenset(t.model_fk for t in _TABLES.values())


def _owner_col(table: _Table) -> Any:
    return getattr(table.row, table.owner_column)


def _entry(model_id: UUID | None, chain_id: UUID | None) -> ModelListEntry:
    if model_id is not None:
        return ModelListModelEntry(model_id=model_id)
    assert chain_id is not None  # ck_<table>_one_target
    return ModelListChainEntry(chain_id=chain_id)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ValidatedList:
    """A list that passed ``validate`` — the only thing ``persist``
    accepts, so the rules live in one place and a write can never skip
    them. By convention only ``validate`` builds one (Python cannot forbid
    constructing it elsewhere; a bug if anything does)."""

    entries: list[ModelListEntry]


#: The API field every owner kind carries its list in — what a refusal's
#: ``setting`` names (``ModelSettingError``).
PERSONA_MODELS_FIELD = "models"
SKILL_MODELS_FIELD = "models"
PERSONA_CHECK_MODELS_FIELD = "check_models"

#: How a persona's Answer check list is named to an admin (a refused chain or
#: model delete): "<persona name> (Answer check)".
ANSWER_CHECK_LABEL = "Answer check"


def system_models_field(setting: SystemModelSetting) -> str:
    """``supervisor_models``, ``guard_models``, …"""
    return f"{SystemModelSetting(setting)}_models"


def owner_models_field(owner: SettingOwner) -> str:
    """The API field *owner*'s list is carried in."""
    if owner.kind == "persona":
        return PERSONA_MODELS_FIELD
    if owner.kind == "persona_check":
        return PERSONA_CHECK_MODELS_FIELD
    if owner.kind == "skill":
        return SKILL_MODELS_FIELD
    return system_models_field(SystemModelSetting(owner.key))


#: The one wording of each refusal (``unknown_*`` add the ids).
SETTING_ERROR_MESSAGES: dict[ModelSettingErrorCode, str] = {
    "empty_list": "This setting needs at least one model.",
    "duplicate_model": "A model may appear only once in a list.",
    "duplicate_chain": "A chain may appear only once in a list.",
    "unknown_model": "Unknown model id(s)",
    "unknown_chain": "Unknown model chain id(s)",
}


def setting_error(
    code: ModelSettingErrorCode, field: str | None, message: str | None = None
) -> ValidationError:
    """A 422 refusing a model setting, with the structured detail the REST
    adapters return (``ModelSettingError``: ``{code, setting, message}``) —
    the client maps it by ``code`` and puts it under ``setting``. The
    message is the exception's text, so a tool caller's refusal reads the
    same sentence."""
    text = message or SETTING_ERROR_MESSAGES[code]
    return ValidationError(
        text,
        detail=ModelSettingError(code=code, setting=field, message=text).model_dump(),
    )


async def validate(
    db: AsyncSession,
    entries: Sequence[ModelListEntry],
    *,
    field: str | None = None,
    required: bool = False,
) -> ValidatedList:
    """Refuse a list that breaks the shared rules (``ValidationError``, 422,
    its ``detail`` a ``ModelSettingError`` naming *field* — the owner's list
    field): an empty list where a model is *required* (a persona); a model
    or a chain listed twice; an unknown model or chain; a *required* list that
    expands to no model at all (only empty chains). Disabled models are
    accepted. The ONE validator: its result is what ``persist`` writes."""
    items = list(entries)
    model_ids = [e.model_id for e in items if isinstance(e, ModelListModelEntry)]
    chain_ids = [e.chain_id for e in items if isinstance(e, ModelListChainEntry)]
    if required and not items:
        raise setting_error("empty_list", field)
    if len(set(model_ids)) != len(model_ids):
        raise setting_error("duplicate_model", field)
    if len(set(chain_ids)) != len(chain_ids):
        raise setting_error("duplicate_chain", field)

    if model_ids:
        found = set(
            (await db.execute(select(LlmModel.id).where(LlmModel.id.in_(model_ids))))
            .scalars()
            .all()
        )
        missing = sorted(str(m) for m in set(model_ids) - found)
        if missing:
            raise setting_error(
                "unknown_model", field, f"{SETTING_ERROR_MESSAGES['unknown_model']}: {missing}"
            )
    if chain_ids:
        found = set(
            (await db.execute(select(ModelChain.id).where(ModelChain.id.in_(chain_ids))))
            .scalars()
            .all()
        )
        missing = sorted(str(c) for c in set(chain_ids) - found)
        if missing:
            raise setting_error(
                "unknown_chain", field, f"{SETTING_ERROR_MESSAGES['unknown_chain']}: {missing}"
            )
    if required and not await expand(db, items):
        # Entries, but no model among them (only empty chains): the run would
        # fail with "no model configured". Disabled members still count.
        raise setting_error(
            "empty_list",
            field,
            "This setting needs at least one model — the chain(s) listed hold none.",
        )
    return ValidatedList(items)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def list_lock_key(owner: SettingOwner) -> tuple[int, int]:
    """``(classid, objid)`` for ``pg_advisory_xact_lock`` on *owner*'s list:
    the fixed ``BACKUP_LIST_LOCK_CLASS`` and a signed 32-bit hash of
    ``"<kind>:<key>"`` (stable across processes — never Python's ``hash``).

    Lock order: a list write takes this lock, THEN a key-share
    lock on the models it names (the INSERT's FK check). A model or provider
    delete no longer writes any list (it is refused while a list holds the
    model), so it never takes a list lock and the two cannot wait on each
    other in a cycle. A transaction writing several system lists takes
    their locks in ``SystemModelSetting`` order."""
    digest = hashlib.blake2b(f"{owner.kind}:{owner.key}".encode(), digest_size=4).digest()
    return BACKUP_LIST_LOCK_CLASS, int.from_bytes(digest, "big", signed=True)


async def _lock_owner(db: AsyncSession, owner: SettingOwner) -> None:
    """Serialize writes of one owner's list: without it two
    transactions both DELETE the committed rows, both INSERT position 0 …,
    and the second commit collides on ``(owner, position)`` — a 500.

    A transaction-scoped ADVISORY lock, not ``SELECT … FOR UPDATE`` on the
    owner's row: a row lock on the ``system_config``
    singleton would serialize unrelated writes. Released at commit/rollback."""
    classid, objid = list_lock_key(owner)
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:classid, :objid)"),
        {"classid": classid, "objid": objid},
    )


async def persist(db: AsyncSession, owner: SettingOwner, validated: ValidatedList) -> None:
    """Replace *owner*'s list with the *validated* entries, in order. Takes
    the list's advisory lock first, so concurrent writes of one list
    serialize. Flushes, never commits: the owner's service commits its row
    and its list together. A model or chain deleted between validation and
    the insert is the same 422 as an unknown one."""
    table = _TABLES[owner.kind]
    await _lock_owner(db, owner)
    try:
        async with db.begin_nested():
            await db.execute(delete(table.row).where(_owner_col(table) == owner.key))
            await db.flush()
            db.add_all(
                table.row(
                    **{table.owner_column: owner.key},
                    position=position,
                    model_id=getattr(entry, "model_id", None),
                    chain_id=getattr(entry, "chain_id", None),
                )
                for position, entry in enumerate(validated.entries)
            )
            await db.flush()
    except IntegrityError as e:
        if constraint_name(e) in (table.chain_fk, table.model_fk):
            raise setting_error(
                "unknown_chain" if constraint_name(e) == table.chain_fk else "unknown_model",
                owner_models_field(owner),
                "A chosen model or chain no longer exists (it was deleted meanwhile) — "
                "reload and pick again.",
            ) from e
        raise


async def load_list(db: AsyncSession, owner: SettingOwner) -> list[ModelListEntry]:
    """*owner*'s list, in order."""
    return (await load_lists_many(db, owner.kind, [owner.key]))[owner.key]


async def load_lists_many(
    db: AsyncSession,
    kind: ModelSettingOwnerKind,
    keys: Iterable[UUID | SystemModelSetting],
) -> dict[Any, list[ModelListEntry]]:
    """Every listed owner's list, in order — one statement however many
    owners (a listing). An owner with no list maps to ``[]``."""
    wanted = list(keys)
    out: dict[Any, list[ModelListEntry]] = {k: [] for k in wanted}
    if not wanted:
        return out
    table = _TABLES[kind]
    owner_col = _owner_col(table)
    rows = await db.execute(
        select(owner_col, table.row.model_id, table.row.chain_id)
        .where(owner_col.in_(wanted))
        .order_by(owner_col, table.row.position)
    )
    for key, model_id, chain_id in rows.all():
        if kind == "system":
            key = SystemModelSetting(key)
        out.setdefault(key, []).append(_entry(model_id, chain_id))
    return out


# ---------------------------------------------------------------------------
# Expansion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExpandedModel:
    """One model of an expanded list, in attempt order. ``via_chain`` /
    ``via_chain_name`` — the chain entry it came from (``None`` for a model
    entry); ``entry_position`` — its entry's 0-based place in the list."""

    model_id: UUID
    via_chain: UUID | None
    via_chain_name: str | None
    entry_position: int
    # What the engine needs to skip-and-trace: the model's
    # name and whether it and its provider are enabled now.
    display_name: str = ""
    model_enabled: bool = True
    provider_enabled: bool = True
    # The model's declared modalities (``llm_models.modalities``) — what the
    # attachment and image checks read, with no further query.
    modalities: tuple[str, ...] = ()

    @property
    def unusable_reason(self) -> str | None:
        """``model_disabled`` / ``provider_disabled`` (the model's own flag
        first, as on the Chains tab), else ``None``."""
        if not self.model_enabled:
            return "model_disabled"
        if not self.provider_enabled:
            return "provider_disabled"
        return None


async def expand(db: AsyncSession, entries: Sequence[ModelListEntry]) -> list[ExpandedModel]:
    """The ordered models a list stands for: a model entry is that model; a
    chain entry is the chain's members in member order (an empty chain is
    nothing). A model already in the expansion is skipped (the first
    occurrence wins). No cap. Disabled models are
    kept, flagged (``unusable_reason``): skipping an unusable model, and
    tracing why, is the engine's job."""
    items = list(entries)
    chain_ids = [e.chain_id for e in items if isinstance(e, ModelListChainEntry)]
    members: dict[UUID, list[UUID]] = {cid: [] for cid in chain_ids}
    names: dict[UUID, str] = {}
    if chain_ids:
        rows = await db.execute(
            select(ModelChainMember.chain_id, ModelChainMember.model_id)
            .where(ModelChainMember.chain_id.in_(chain_ids))
            .order_by(ModelChainMember.chain_id, ModelChainMember.position)
        )
        for chain_id, model_id in rows.all():
            members[chain_id].append(model_id)
        names = dict(
            (
                await db.execute(
                    select(ModelChain.id, ModelChain.name).where(ModelChain.id.in_(chain_ids))
                )
            )
            .tuples()
            .all()
        )

    model_ids = {e.model_id for e in items if isinstance(e, ModelListModelEntry)}
    for ids in members.values():
        model_ids.update(ids)
    info: dict[UUID, tuple[str, bool, bool, tuple[str, ...]]] = {}
    if model_ids:
        rows = await db.execute(
            select(
                LlmModel.id,
                LlmModel.display_name,
                LlmModel.enabled,
                LlmProvider.enabled,
                LlmModel.modalities,
            )
            .join(LlmProvider, LlmProvider.id == LlmModel.provider_id)
            .where(LlmModel.id.in_(model_ids))
        )
        info = {
            mid: (name, m_on, p_on, tuple(mods or ())) for mid, name, m_on, p_on, mods in rows.all()
        }

    seen: set[UUID] = set()
    out: list[ExpandedModel] = []
    for position, entry in enumerate(items):
        if isinstance(entry, ModelListModelEntry):
            candidates = [(entry.model_id, None)]
        else:
            candidates = [(m, entry.chain_id) for m in members.get(entry.chain_id, [])]
        for model_id, chain_id in candidates:
            if model_id in seen:
                continue
            seen.add(model_id)
            name, model_on, provider_on, modalities = info.get(model_id, ("", False, False, ()))
            out.append(
                ExpandedModel(
                    model_id=model_id,
                    via_chain=chain_id,
                    via_chain_name=names.get(chain_id) if chain_id is not None else None,
                    entry_position=position,
                    display_name=name,
                    model_enabled=model_on,
                    provider_enabled=provider_on,
                    modalities=modalities,
                )
            )
    return out


def first_usable(expanded: Iterable[ExpandedModel]) -> ExpandedModel | None:
    """The first model of an expansion whose model AND provider are enabled."""
    return next((m for m in expanded if m.unusable_reason is None), None)


async def effective_owner(
    db: AsyncSession, persona_id: UUID, skill_id: UUID | None = None
) -> SettingOwner:
    """Whose list a persona-scoped run uses: the
    invoked skill's own list when it has one, else the persona's — an EMPTY
    skill list means "the offering persona's list"."""
    if skill_id is not None:
        skill_owner = SettingOwner.skill(skill_id)
        if await load_list(db, skill_owner):
            return skill_owner
    return SettingOwner.persona(persona_id)


async def first_usable_model(
    db: AsyncSession, owner: SettingOwner | Sequence[SettingOwner]
) -> ExpandedModel | None:
    """THE reader for code that needs one model of a setting: the first enabled model of the
    owner's expanded list —
    ``None`` when the list is empty or nothing in it is enabled. Given
    several owners in order of preference (a skill, then its persona), the
    first with a NON-EMPTY list is the setting; it is not
    skipped over when nothing in it is enabled — that is the run's own
    answer too."""
    owners = [owner] if isinstance(owner, SettingOwner) else list(owner)
    for candidate in owners:
        entries = await load_list(db, candidate)
        if entries:
            return first_usable(await expand(db, entries))
    return None


# ---------------------------------------------------------------------------
# Owner naming (the chain-usage finders, the model-delete blockers)
# ---------------------------------------------------------------------------


async def _owner_refs(
    db: AsyncSession, kind: ModelSettingOwnerKind, keys: Iterable[Any]
) -> list[tuple[UUID | None, str]]:
    """``(id, name)`` per owner, sorted by name — how an admin is told which
    setting it is."""
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return []
    if kind in ("persona", "persona_check"):
        rows = await db.execute(select(Persona.id, Persona.name).where(Persona.id.in_(wanted)))
        suffix = f" ({ANSWER_CHECK_LABEL})" if kind == "persona_check" else ""
        refs = [(pid, f"{name}{suffix}") for pid, name in rows.all()]
    elif kind == "skill":
        rows = await db.execute(select(Skill.id, Skill.display_name).where(Skill.id.in_(wanted)))
        refs = [(sid, name) for sid, name in rows.all()]
    else:
        refs = [(None, SYSTEM_SETTING_LABELS[SystemModelSetting(k)]) for k in wanted]
    return sorted(refs, key=lambda r: (r[1], str(r[0])))


def _make_finder(kind: ModelSettingOwnerKind):
    table = _TABLES[kind]

    async def find(db: AsyncSession, chain_id: UUID) -> list[ModelChainUsage]:
        keys = (
            (
                await db.execute(
                    select(_owner_col(table)).where(table.row.chain_id == chain_id).distinct()
                )
            )
            .scalars()
            .all()
        )
        return [
            ModelChainUsage(kind=kind, id=ref_id, name=name)
            for ref_id, name in await _owner_refs(db, kind, keys)
        ]

    find.__name__ = f"find_{kind}_chain_usages"
    return find


for _kind, _table in _TABLES.items():
    register_chain_usage_finder(_kind, _make_finder(_kind), table=_table.row.__tablename__)


@dataclass(frozen=True)
class ListOwner:
    """One setting whose list holds a model: ``kind`` / ``id`` / ``name``
    name its owner (``id`` is ``None`` for a system setting, whose ``name``
    is its label); ``setting`` is the system setting's key; ``via_chain`` the
    chain it holds the model through (``None`` = a direct entry)."""

    kind: ModelSettingOwnerKind
    id: UUID | None
    name: str
    setting: SystemModelSetting | None = None
    via_chain: str | None = None


async def models_using(db: AsyncSession, model_ids: Iterable[UUID]) -> list[ListOwner]:
    """Every list that holds one of *model_ids* — as a model entry, or
    through a chain the list holds (such a model
    cannot be deleted). Persona lists first, then personas' Answer check lists,
    then skills, then system settings, each by name; an owner holding the model both ways is named
    once (the direct entry)."""
    ids = set(model_ids)
    if not ids:
        return []
    chains = {
        cid: name
        for cid, name in (
            await db.execute(
                select(ModelChain.id, ModelChain.name)
                .join(ModelChainMember, ModelChainMember.chain_id == ModelChain.id)
                .where(ModelChainMember.model_id.in_(ids))
            )
        )
        .tuples()
        .all()
    }
    out: list[ListOwner] = []
    for kind, table in _TABLES.items():
        owner_col = _owner_col(table)
        rows = (
            await db.execute(
                select(owner_col, table.row.model_id, table.row.chain_id).where(
                    table.row.model_id.in_(ids) | table.row.chain_id.in_(list(chains))
                )
            )
        ).all()
        direct = {key for key, model_id, _chain in rows if model_id is not None}
        via: dict[Any, str] = {}
        for key, model_id, chain_id in rows:
            if model_id is None and key not in direct:
                via.setdefault(key, chains[chain_id])
        keys = [*direct, *via]
        if kind == "skill" and keys:
            # A PERSONAL skill is hidden from every admin surface (it must
            # never leak into a 409); the FK still protects its row.
            shared = set(
                (await db.execute(select(Skill.id).where(Skill.id.in_(keys), skill_is_shared())))
                .scalars()
                .all()
            )
            keys = [k for k in keys if k in shared]
        if kind == "system":
            names = {k: SYSTEM_SETTING_LABELS[SystemModelSetting(k)] for k in keys}
        else:
            names = {ref_id: name for ref_id, name in await _owner_refs(db, kind, keys)}
        for key in keys:
            out.append(
                ListOwner(
                    kind=kind,
                    id=None if kind == "system" else key,
                    name=names[key],
                    setting=SystemModelSetting(key) if kind == "system" else None,
                    via_chain=None if key in direct else via[key],
                )
            )
    return sorted(
        out,
        key=lambda o: (("persona", "persona_check", "skill", "system").index(o.kind), o.name),
    )
