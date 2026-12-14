"""Service layer for the admin Skills domain (declared-tool-set
reshape).

Moved verbatim (behavior-preserving) out of ``backend/api/admin/skills.py``
— mirrors ``backend/services/automation_blocks.py``'s convention: service
functions are HTTP-agnostic (never import or raise
``fastapi.HTTPException``, only ``backend.services.errors.ServiceError``
subclasses) so they can be called directly by either a REST handler
(``backend/api/admin/skills.py``) or an Admin Control MCP tool
(``backend/admin_agent/tools/skills.py`` / ``skills_write.py``). Each caller
translates a raised ``ServiceError`` into its own transport's error shape.

All validation (declared servers exist, name->slug uniqueness, the
optional persona to attach to exists and is shared) and the
``write_admin_action`` audit writes live here now —
preserving the exact ``AdminActionType``s and payload shapes the
pre-refactor REST handlers used (``SKILL_CONFIRMED`` for create/update,
``CONFIG_FIX_APPLIED`` for delete), so the REST path and the Admin
Control tools produce IDENTICAL ``skills``/``skill_tools`` rows AND
IDENTICAL ``audit_admin_actions`` rows regardless of entry path.

A skill's dispatchable tools are its ``skill_tools`` rows,
authoritatively — ``create_skill``/``update_skill`` write and maintain that
table directly (``SkillCreate.tools``/``SkillUpdate.tools``, a
``list[DeclaredToolIn]``), there is no more single ``(mcp_server_id,
mcp_tool)`` pair on ``Skill`` itself. ``update_skill``'s ``tools``, when
provided, REPLACES the entire declared set (delete-then-recreate under the
same transaction) — there is no per-tool PATCH (that's the
admin UI's job, over this same replace-the-whole-set primitive).

``mutating`` on each declared tool is an explicit ADMIN OVERRIDE (see
migration 0083's docstring for why it moved off ``skills.mutating`` onto
the join row). The wire has three distinct states, and omitting the field
vs. sending it explicitly as ``null`` are NOT the same thing even though
both parse to Python ``None`` (see ``DeclaredToolIn``'s docstring and
``_build_skill_tool_rows``): an OMITTED ``mutating`` is the old
create-time convenience — ``infer_mutating`` runs ONCE at write time and
the result is cached onto that ``skill_tools`` row, exactly mirroring the
legacy ``create_skill`` behaviour for a skill's single tool; an
EXPLICIT ``null`` means "no override" — it is stored as NULL, never
inferred or cached, and resolved live via ``infer_mutating`` at dispatch
time — this is how an admin clears a previously-set override back to
fail-safe. ``backend.mcp_client.mutating.reclassify_null_skills_for_server`` is
what revisits a still-NULL value later, same as before.

Bulk creation (``POST /api/admin/skills/bulk``) and AI-assisted description
drafting moved here as their own service functions
(``bulk_create_skills`` / ``draft_description``) — they remain admin-UI-only
helpers, not part of the single-skill CRUD surface the Admin Control tools
expose, and bulk keeps its single-audit-row-per-batch semantics (it is
deliberately NOT routed through per-call ``create_skill``, which writes one
audit row PER skill). Bulk creates one SINGLE-tool skill per requested tool
name — its own ``BulkSkillCreate`` shape (one server, many tool names) is
unrelated to ``SkillCreate.tools`` and is untouched beyond also
writing a ``skill_tools`` row per created skill.

skills have no group any more. A skill reaches
users only through the personas offering it (``persona_skills``);
``SkillResponse.personas`` names the shared ones. Personal skills (owned by
an employee, ``skills.owner_user_id``) stay hidden from every function here.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.admin_agent.skill_description import SkillDescriptionDraft, draft_skill_description
from backend.agents.llm import _aggregate_usage
from backend.constants import CONSULT_PERSONA_TOOL_NAME, READ_MORE_TOOL_NAME
from backend.db.constants import AdminActionStatus, AdminActionType
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.personas import Persona, PersonaSkill
from backend.db.slug import slugify, unique_slug
from backend.mcp_client.mutating import infer_mutating
from backend.mcp_client.tool_resolver import resolve_server_tools
from backend.schemas.model_settings import ModelListEntry
from backend.schemas.skills import (
    BulkSkillCreate,
    BulkSkillResult,
    DeclaredTool,
    DeclaredToolIn,
    SkillCreate,
    SkillPersonaRef,
    SkillResponse,
    SkillUpdate,
    SkippedTool,
)
from backend.services import automation_approval_sync as approval_sync
from backend.services import model_settings
from backend.services._persona_scope import is_personal_skill, skill_is_shared
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action


def _humanize(name: str) -> str:
    return name.replace("_", " ").replace("-", " ").strip().title()


def _reject_reserved_skill_name(slug: str) -> None:
    """Reject a skill ``name`` (slug) that collides with a reserved,
    first-party tool name.

    `consult_persona` is registered as a pydantic-ai
    ``Tool`` by ``PersonaSubagent._build_consult_tool`` ALONGSIDE a skill's
    real tools whenever the turn has at least one consult target — a
    skill sharing that exact name would collide with it in the
    SAME tool set (pydantic-ai raises ``UserError: Tool name conflicts...``
    the instant such a turn tries to register both — see
    ``PersonaSubagent.run``'s own defense-in-depth check for the case this
    guard doesn't catch, e.g. legacy/out-of-band data).

    Only ``create_skill`` can actually reach this today — a skill's
    ``name`` is immutable after creation (``SkillUpdate`` carries no
    ``name`` field), so ``update_skill`` calls this too only as
    forward-looking defense in depth, in case a future revision ever adds
    one; it is currently unreachable from there.
    """
    # `read_more` is the same kind of first-party tool name.
    if slug in (CONSULT_PERSONA_TOOL_NAME, READ_MORE_TOOL_NAME):
        raise ConflictError(f"{slug!r} is a reserved name and cannot be used for a skill")


def skill_to_response(
    skill: Skill,
    tools: list[SkillTool],
    personas: list[SkillPersonaRef] | None = None,
    *,
    models: list[ModelListEntry],
) -> SkillResponse:
    """Serialize a ``Skill`` ORM row + its declared tools (and the shared
    personas offering it, ``_personas_by_skill``) to the API response shape.

    ``tools`` is passed explicitly rather than read off ``skill.declared_tools``
    so every caller is forced to have already loaded it (``selectinload`` on
    the query, or the freshly-flushed list this same request just wrote) —
    reading a lazy async relationship attribute here would risk a
    ``MissingGreenlet`` if a caller ever forgot to eager-load it.
    ``models`` — the override's model list, loaded by
    the caller through ``backend.services.model_settings`` (batched for a
    listing).
    """
    return SkillResponse(
        id=skill.id,
        name=skill.name,
        display_name=skill.display_name,
        description=skill.description,
        expects=skill.expects,
        instructions=skill.instructions,
        models=models,
        subagent_model_updated_at=skill.subagent_model_updated_at,
        tools=[DeclaredTool.model_validate(t) for t in tools],
        personas=personas or [],
        created_at=skill.created_at,
    )


async def _personas_by_skill(
    db: AsyncSession, skill_ids: list[UUID]
) -> dict[UUID, list[SkillPersonaRef]]:
    """The personas offering each skill, in persona creation order —
    one statement for the whole set."""
    out: dict[UUID, list[SkillPersonaRef]] = {sid: [] for sid in skill_ids}
    if not skill_ids:
        return out
    result = await db.execute(
        select(PersonaSkill.skill_id, Persona.id, Persona.name)
        .join(Persona, Persona.id == PersonaSkill.persona_id)
        .where(PersonaSkill.skill_id.in_(skill_ids))
        .order_by(Persona.created_at, Persona.id)
    )
    for skill_id, persona_id, name in result.all():
        out[skill_id].append(SkillPersonaRef(id=persona_id, name=name))
    return out


async def _attach_target(db: AsyncSession, persona_id: UUID | None) -> Persona | None:
    """The persona a create should attach to, validated — 400 for an
    unknown one."""
    if persona_id is None:
        return None
    persona = await db.get(Persona, persona_id)
    if persona is None:
        raise ValidationError(f"Persona '{persona_id}' not found", status_code=400)
    return persona


async def _declared_tools_for(db: AsyncSession, skill_id: UUID) -> list[SkillTool]:
    result = await db.execute(
        select(SkillTool)
        .where(SkillTool.skill_id == skill_id)
        .order_by(SkillTool.created_at, SkillTool.id)
    )
    return list(result.scalars().all())


async def list_skills(persona_id: UUID | None = None) -> list[SkillResponse]:
    """List library skills, by display name — only those *persona_id*
    offers when given.

    Excludes every PERSONAL skill (``skills.owner_user_id`` set):
    #personal skills are hidden from
    every admin surface entirely, not merely read-only — see
    ``get_skill``/``update_skill``/``delete_skill`` below for the matching
    404 on a direct id lookup.
    """
    async with session() as db:
        stmt = (
            select(Skill)
            .where(skill_is_shared())
            .options(selectinload(Skill.declared_tools))
            .order_by(Skill.display_name, Skill.id)
        )
        if persona_id is not None:
            stmt = stmt.where(
                Skill.id.in_(
                    select(PersonaSkill.skill_id).where(PersonaSkill.persona_id == persona_id)
                )
            )
        result = await db.execute(stmt)
        skills = list(result.scalars().all())
        personas = await _personas_by_skill(db, [s.id for s in skills])
        lists = await model_settings.load_lists_many(db, "skill", [s.id for s in skills])
        return [
            skill_to_response(s, s.declared_tools, personas[s.id], models=lists[s.id])
            for s in skills
        ]


async def get_skill(skill_id: UUID) -> SkillResponse:
    """Return a single skill by id.

    Raises ``NotFoundError`` if no skill with ``skill_id`` exists, OR if it
    is a PERSONAL skill — hidden from
    admins entirely, indistinguishable from a skill that doesn't exist.
    """
    async with session() as db:
        # populate_existing=True: without it, AsyncSession.get() skips
        # re-querying (and so skips applying `options`) whenever the row is
        # already in the session's identity map — e.g. right after
        # create_skill/update_skill wrote it on the SAME session (a real
        # shape in tests that share one session, and in any caller that
        # reuses a session across calls) — which would leave
        # `declared_tools` unloaded and crash on access (MissingGreenlet).
        skill = await db.get(
            Skill,
            skill_id,
            options=[selectinload(Skill.declared_tools)],
            populate_existing=True,
        )
        if skill is None or await is_personal_skill(db, skill.id):
            raise NotFoundError("Skill not found")
        personas = await _personas_by_skill(db, [skill.id])
        return skill_to_response(
            skill,
            skill.declared_tools,
            personas[skill.id],
            models=await model_settings.load_list(db, model_settings.SettingOwner.skill(skill.id)),
        )


async def _validate_mcp_servers(db: AsyncSession, server_ids: set[UUID]) -> None:
    for server_id in server_ids:
        server = await db.get(McpServer, server_id)
        if server is None:
            raise ValidationError(
                f"MCP server '{server_id}' not found",
                status_code=400,
            )


async def _build_skill_tool_rows(
    db: AsyncSession, skill_id: UUID, declared: list[DeclaredToolIn]
) -> list[SkillTool]:
    """Build (unflushed) ``SkillTool`` rows for *declared*.

    ``mutating`` has THREE distinct wire states, and omitted vs. explicit
    ``null`` are not the same thing even though both parse to Python
    ``None`` — see ``DeclaredToolIn``'s docstring:

    - **Omitted** (``"mutating" not in t.model_fields_set``): the old
      create-time convenience — ``infer_mutating`` runs ONCE now and the
      inferred value is cached onto the row.
    - **Explicit ``null``**: an explicit "no override" — NOT inferred, NOT
      cached. NULL is stored as-is and resolved live via ``infer_mutating``
      at dispatch time (``backend.agents.groups.base``). This is how an
      admin clears a previously-set override back to fail-safe — collapsing it into
      "infer now and cache" would silently re-introduce a cached value the
      admin explicitly asked to clear.
    - **Explicit ``true``/``false``**: an override that wins outright.
    """
    rows: list[SkillTool] = []
    for t in declared:
        if "mutating" not in t.model_fields_set:
            mutating_value = await infer_mutating(db, t.mcp_server_id, t.mcp_tool)
        else:
            mutating_value = t.mutating
        rows.append(
            SkillTool(
                id=uuid.uuid4(),
                skill_id=skill_id,
                mcp_server_id=t.mcp_server_id,
                mcp_tool=t.mcp_tool,
                mutating=mutating_value,
            )
        )
    return rows


async def create_skill(actor: Actor, body: SkillCreate) -> SkillResponse:
    """Create a new skill with its declared tool set, write its audit row, and return it.

    Raises ``ValidationError`` (HTTP 400) when any ``tools[].mcp_server_id``
    doesn't reference a known server or ``persona_id`` doesn't name a
    shared persona, or (HTTP 422) when an explicit ``name`` is blank.
    Raises ``ConflictError`` (HTTP 409) when an explicit ``name`` collides
    with an existing skill's slug. Emptiness and within-request
    duplicate-pair rejection happen at the schema layer (``SkillCreate``
    validators) before this function is ever called.

    With ``persona_id`` the new skill is attached to that persona in the
    same transaction (a ``persona_skills`` row); without it the skill sits
    in the library, reachable by nobody until a persona attaches it.
    """
    async with session() as db:
        await _validate_mcp_servers(db, {t.mcp_server_id for t in body.tools})
        persona = await _attach_target(db, body.persona_id)
        # The override list, checked whole.
        setting = await model_settings.validate(
            db, body.models, field=model_settings.SKILL_MODELS_FIELD
        )

        # Derive slug from display_name when not explicitly supplied.
        if body.name:
            # Power-user override: accept it as-is (strip + validate uniqueness).
            slug = body.name.strip()
            if not slug:
                raise ValidationError("name must not be blank")
            _reject_reserved_skill_name(slug)
            existing = await db.execute(select(Skill).where(Skill.name == slug))
            if existing.scalar_one_or_none() is not None:
                raise ConflictError(f"A skill named {slug!r} already exists")
        else:
            slug = await unique_slug(db, Skill, slugify(body.display_name))
            # Unreachable via this branch in practice (`slugify` always
            # replaces underscores with hyphens, so it can only ever
            # produce "consult-persona", never "consult_persona") — called
            # anyway for symmetry with the explicit-name branch above,
            # rather than relying on that transformation detail to hold.
            _reject_reserved_skill_name(slug)

        # display_name is already required; strip it.
        trimmed_display_name = body.display_name.strip() or _humanize(slug)

        skill = Skill(
            id=uuid.uuid4(),
            name=slug,
            display_name=trimmed_display_name,
            description=body.description,
            expects=body.expects,
            instructions=body.instructions,
        )
        db.add(skill)

        tool_rows = await _build_skill_tool_rows(db, skill.id, body.tools)
        for row in tool_rows:
            db.add(row)

        if persona is not None:
            db.add(PersonaSkill(persona_id=persona.id, skill_id=skill.id))

        if setting.entries:
            await db.flush()
            await model_settings.persist(db, model_settings.SettingOwner.skill(skill.id), setting)

        await db.commit()
        await db.refresh(skill)
        for row in tool_rows:
            await db.refresh(row)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SKILL_CONFIRMED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "id": str(skill.id),
                "name": slug,
                **body.model_dump(exclude={"name"}, mode="json"),
            },
            tables_written=(
                ["skills", "skill_tools", "persona_skills"]
                if persona is not None
                else ["skills", "skill_tools"]
            )
            + (["skill_model_entries"] if setting.entries else []),
        )
        personas = await _personas_by_skill(db, [skill.id])
        return skill_to_response(skill, tool_rows, personas[skill.id], models=setting.entries)


async def update_skill(actor: Actor, skill_id: UUID, patch: SkillUpdate) -> SkillResponse:
    """Partially update a skill, write its audit row, and return it.

    Only fields present on ``patch`` are applied (``exclude_unset``).
    ``patch.tools``, when provided, REPLACES the entire declared tool set
    (delete-then-recreate in this same transaction) — see the module
    docstring.

    Raises ``NotFoundError`` (HTTP 404) if ``skill_id`` doesn't exist, OR if
    it is a PERSONAL skill — the admin
    surface cannot edit an employee's own skill; hidden entirely, not just
    read-only.
    Raises ``ValidationError`` (HTTP 400) when a supplied ``tools[].mcp_server_id``
    doesn't reference a known server.
    """
    async with session() as db:
        skill = await db.get(Skill, skill_id)
        if skill is None or await is_personal_skill(db, skill_id):
            raise NotFoundError("Skill not found")

        # name (slug) is immutable after creation — SkillUpdate has no name field.
        # Forward-looking defense in depth, in case a
        # future revision ever adds a `name` field to `SkillUpdate` — see
        # `_reject_reserved_skill_name`'s docstring. Currently unreachable
        # (there is no `"name"` key `updates` below could ever carry), but
        # the guard is in place rather than needing to be remembered.
        _maybe_name = patch.model_dump(exclude_unset=True).get("name")
        if _maybe_name is not None:
            _reject_reserved_skill_name(_maybe_name)

        # Defense-in-depth: strip display_name if provided.
        if patch.display_name is not None:
            patch = patch.model_copy(update={"display_name": patch.display_name.strip()})

        updates = patch.model_dump(exclude_unset=True, exclude={"tools"})

        # Never write an empty display_name — drop it from the update if blank.
        if "display_name" in updates and not updates["display_name"]:
            del updates["display_name"]

        if patch.tools is not None:
            await _validate_mcp_servers(db, {t.mcp_server_id for t in patch.tools})

        # The override list, checked whole by the shared
        # service (``null`` and ``[]`` clear it); not a column on the row.
        owner = model_settings.SettingOwner.skill(skill_id)
        updates.pop("models", None)
        setting = (
            await model_settings.validate(
                db, patch.models or [], field=model_settings.SKILL_MODELS_FIELD
            )
            if "models" in patch.model_fields_set
            else None
        )

        if setting is not None:
            skill.subagent_model_updated_at = datetime.now(UTC)
        # An edit of what the skill says or may call clears the approvals of
        # every own-automation step that runs it.
        instructions_changed = (
            "instructions" in updates and updates["instructions"] != skill.instructions
        )
        skill_changed = instructions_changed or (
            patch.tools is not None
            and {(t.mcp_server_id, t.mcp_tool) for t in patch.tools}
            != {(r.mcp_server_id, r.mcp_tool) for r in await _declared_tools_for(db, skill_id)}
        )
        for field, value in updates.items():
            setattr(skill, field, value)
        if setting is not None:
            await model_settings.persist(db, owner, setting)

        tool_rows: list[SkillTool]
        if patch.tools is not None:
            await db.execute(delete(SkillTool).where(SkillTool.skill_id == skill_id))
            tool_rows = await _build_skill_tool_rows(db, skill_id, patch.tools)
            for row in tool_rows:
                db.add(row)
        else:
            tool_rows = []  # placeholder; re-fetched after commit below

        cleared = await approval_sync.clear_for_skill_edit(db, skill_id) if skill_changed else []
        await db.commit()
        approval_sync.audit(cleared, reason=approval_sync.REASON_SKILL_EDITED)
        await db.refresh(skill)
        if patch.tools is not None:
            for row in tool_rows:
                await db.refresh(row)
        else:
            tool_rows = await _declared_tools_for(db, skill_id)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SKILL_CONFIRMED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "id": str(skill_id),
                **patch.model_dump(exclude_none=True, mode="json"),
                # The resulting list when the setting was touched, so a clear
                # (``null``) is kept as ``[]`` rather than dropped by
                # ``exclude_none``.
                **(
                    {"models": [e.model_dump(mode="json") for e in setting.entries]}
                    if setting is not None
                    else {}
                ),
            },
            tables_written=(["skills", "skill_tools"] if patch.tools is not None else ["skills"])
            + (["skill_model_entries"] if setting is not None else []),
        )
        personas = await _personas_by_skill(db, [skill_id])
        return skill_to_response(
            skill,
            tool_rows,
            personas[skill_id],
            models=await model_settings.load_list(db, owner),
        )


async def delete_skill(actor: Actor, skill_id: UUID) -> None:
    """Delete a skill and write its audit row.

    Raises ``NotFoundError`` (HTTP 404) when the skill does not exist, OR
    when it is a PERSONAL skill — hidden
    from admins entirely; the owner's own DELETE endpoint
    (``backend.services.personal_skills.delete_personal_skill``) is the
    only way to remove one.
    """
    async with session() as db:
        skill = await db.get(Skill, skill_id)
        if skill is None or await is_personal_skill(db, skill_id):
            raise NotFoundError("Skill not found")
        # skill_tools rows cascade via ON DELETE CASCADE (see migration 0081) —
        # no explicit cleanup needed here.
        await db.delete(skill)
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"deleted_id": str(skill_id)},
            tables_written=["skills", "skill_tools"],
        )


async def bulk_create_skills(actor: Actor, body: BulkSkillCreate) -> BulkSkillResult:
    """Bulk-create one library skill per tool of a single MCP server.

    For each requested tool name, in order:
    - not present on the server → skipped with reason ``"unknown_tool"``
    - a shared skill already declares exactly this one tool+server (and
      nothing else) → skipped with reason ``"name_exists"``
    - otherwise → create a single-tool Skill (``description`` defaulted to
      the tool's manifest description, ``instructions`` empty;
      the manifest text went to ``routing_description`` until that column
      was dropped) plus its one ``skill_tools`` row

    All creates are committed in a single transaction. One
    ``write_admin_action`` summarises the entire batch (deliberately NOT
    routed through ``create_skill``, which writes one audit row PER skill —
    see the module docstring).

    With ``persona_id`` each created skill is also attached to that
    shared persona — mirrors ``create_skill``.

    Raises ``ValidationError`` (HTTP 400) when ``persona_id`` doesn't name
    a shared persona or ``mcp_server_id`` doesn't reference a known server.
    """
    async with session() as db:
        persona = await _attach_target(db, body.persona_id)

        server = await db.get(McpServer, body.mcp_server_id)
        if server is None:
            raise ValidationError(
                f"MCP server '{body.mcp_server_id}' not found",
                status_code=400,
            )

        # Resolve available tools for this server.
        available_tools = await resolve_server_tools(db, server)

        created_skills: list[Skill] = []
        created_tool_rows: dict[UUID, SkillTool] = {}
        skipped: list[SkippedTool] = []

        for tool_name in body.mcp_tools:
            # Not available on this server → skip.
            if tool_name not in available_tools:
                skipped.append(SkippedTool(mcp_tool=tool_name, reason="unknown_tool"))
                continue

            # A shared single-tool skill for exactly this tool+server is
            # already in the library → skip. Excludes personal skills
            # (hidden from admins entirely), so an invisible personal skill declaring the
            # same pair must never make a bulk-add look like it already
            # exists.
            single_tool_skills = (
                select(SkillTool.skill_id)
                .group_by(SkillTool.skill_id)
                .having(func.count(SkillTool.id) == 1)
            )
            existing = await db.execute(
                select(Skill.id)
                .join(SkillTool, SkillTool.skill_id == Skill.id)
                .where(
                    SkillTool.mcp_server_id == body.mcp_server_id,
                    SkillTool.mcp_tool == tool_name,
                    Skill.id.in_(single_tool_skills),
                    skill_is_shared(),
                )
            )
            if existing.first() is not None:
                skipped.append(SkippedTool(mcp_tool=tool_name, reason="name_exists"))
                continue

            # Derive slug from humanized display_name; auto-dedupe against existing DB rows.
            human_display_name = _humanize(tool_name)
            candidate_slug = await unique_slug(db, Skill, slugify(human_display_name))

            # Guard: also dedupe against already-created in-batch names (unique_slug only
            # queries committed DB rows, not the current unflushed batch).
            in_batch_names = {s.name for s in created_skills}
            base_slug = slugify(human_display_name)
            suffix = 2
            while candidate_slug in in_batch_names:
                candidate_slug = f"{base_slug}-{suffix}"
                suffix += 1

            # Infer the mutating flag from the HTTP method (wrapper/HTTP only; null otherwise).
            inferred_mutating = await infer_mutating(db, body.mcp_server_id, tool_name)

            # Create the skill + its one declared tool.
            # One skill per manifest tool —
            # its description defaults to that tool's own manifest
            # description (None when the manifest has none — the text the
            # `/` picker shows; it moved here from the dropped
            # routing_description), and its instructions start empty (a
            # bulk-created skill has no task-specific prompt until an admin
            # writes one).
            skill = Skill(
                id=uuid.uuid4(),
                name=candidate_slug,
                display_name=human_display_name,
                description=available_tools[tool_name].get("description") or None,
                instructions="",
                enabled=True,
            )
            db.add(skill)
            tool_row = SkillTool(
                id=uuid.uuid4(),
                skill_id=skill.id,
                mcp_server_id=body.mcp_server_id,
                mcp_tool=tool_name,
                mutating=inferred_mutating,
            )
            db.add(tool_row)
            if persona is not None:
                db.add(PersonaSkill(persona_id=persona.id, skill_id=skill.id))
            created_skills.append(skill)
            created_tool_rows[skill.id] = tool_row

        # Single commit for all creates.
        if created_skills:
            await db.commit()
            for skill in created_skills:
                await db.refresh(skill)
                await db.refresh(created_tool_rows[skill.id])

        # Emit one admin action summarising the batch.
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SKILL_CONFIRMED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "persona_id": str(body.persona_id) if body.persona_id else None,
                "mcp_server_id": str(body.mcp_server_id),
                "created": [s.name for s in created_skills],
                "skipped": [{"mcp_tool": sk.mcp_tool, "reason": sk.reason} for sk in skipped],
            },
            tables_written=(
                ["skills", "skill_tools", "persona_skills"]
                if persona is not None and created_skills
                else ["skills", "skill_tools"]
            ),
        )

        personas = await _personas_by_skill(db, [s.id for s in created_skills])
        return BulkSkillResult(
            created=[
                skill_to_response(s, [created_tool_rows[s.id]], personas[s.id], models=[])
                for s in created_skills
            ],
            skipped=skipped,
        )


async def draft_description(
    actor: Actor, mcp_server_id: UUID, mcp_tool: str
) -> SkillDescriptionDraft:
    """Generate a draft LLM-facing skill description from a tool's own metadata.

    Resolves the tool's ``description`` and ``input_schema`` server-side using
    the same logic as ``GET /api/admin/tools/mcp-servers/{id}/tools``:
    ``resolve_server_tools`` — every kind: a native server's cached
    ``capability_manifest``, a wrapper's operations, a local server's
    declared manifest, an environment's synthesised one.

    Threads an ``audit_event_id`` + usage accumulator into the LLM call and
    writes a ``SKILL_DRAFTED`` admin-action row carrying the aggregated token
    usage — the telemetry contract from the 2026-06-10 admin-AI wiring.

    Raises ``NotFoundError`` (HTTP 404) if the MCP server is not found, and
    ``ValidationError`` (HTTP 400) if the tool name is not found on that
    server or the admin agent model is not configured.
    """
    async with session() as db:
        server = await db.get(McpServer, mcp_server_id)
        if server is None:
            raise NotFoundError("MCP server not found")

        # Resolve the tool from the server's manifest, per kind — the same
        # resolver list_mcp_server_tools in mcp_servers.py reads.
        tool_meta = (await resolve_server_tools(db, server)).get(mcp_tool)
        if tool_meta is None:
            raise ValidationError(
                f"Tool {mcp_tool!r} not found on server {server.display_name!r}",
                status_code=400,
            )

        tool_description: str | None = tool_meta.get("description")
        tool_input_schema: dict | None = tool_meta.get("input_schema")

        audit_event_id = uuid4()
        seq = [0]
        usage_acc: list[dict] = []

        try:
            draft = await draft_skill_description(
                tool_name=mcp_tool,
                tool_description=tool_description,
                tool_input_schema=tool_input_schema,
                db=db,
                audit_event_id=audit_event_id,
                seq=seq,
                usage_out=usage_acc,
            )
        except ValueError as exc:
            raise ValidationError(str(exc), status_code=400) from exc

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SKILL_DRAFTED,
            status=AdminActionStatus.DRAFTED,
            draft_payload={
                "mcp_tool": mcp_tool,
                "mcp_server_id": str(mcp_server_id),
                "audit_event_id": str(audit_event_id),
                "token_usage": _aggregate_usage(usage_acc),
            },
        )

        return draft
