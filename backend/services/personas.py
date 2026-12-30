"""Service layer for the admin Personas domain.

HTTP-agnostic (never imports or raises ``fastapi.HTTPException``, only
``backend.services.errors.ServiceError`` subclasses) so it can be called by
both the REST handler (``backend/api/admin/personas.py``) and the Admin
Control MCP tools (``backend/admin_agent/tools/personas.py`` /
``personas_write.py``) — mirrors ``backend/services/skills.py``'s
convention exactly.

Scope: admin authoring/display of personas and their attachments. Those attachments GOVERN: a
persona is the
routing container, its ``persona_skills`` rows are exactly what a
conversation selecting it routes among, and a user reaches them by being
connected to the persona (``backend/services/user_personas.py``). The
legacy read-only "Access" roles list went with persona grants.

Create semantics: a persona is a row of its own
— no backing group since migration 0108. Every persona is admin-authored
(retired the per-employee private persona). ``enabled`` is the
persona's own flag.

Personal skills on the admin surfaces: an
employee's personal skills are taught on a persona (``skills.
owner_persona_id``) but are hidden from every admin surface — the detail
shows none, the rail counts none. Deleting the
persona deletes the personal skills taught on it (FK CASCADE).

Delete semantics: ``persona_skills``/``persona_automations``/
``user_personas``/``conversation_personas`` rows cascade via their FKs and
never touch the attached shared skills or blueprints — they stay in the
library. A persona delete is never refused.

Attach idempotency (also decided here): re-attaching an already-attached
skill is a **no-op**, not a 409 — ``attach_skill`` returns the existing
attachment's summary unchanged and writes no audit row (nothing changed).
The ``UNIQUE(persona_id, skill_id)`` constraint still exists as the DB-level
backstop; this module just never lets it fire in normal use.

Name uniqueness (decided 2026-09-15; split):
a persona's name is case-insensitively unique.
``create_persona``/``update_persona`` check via
``check_persona_name_unique`` (a plain SELECT, excluding the persona's own
row on update) and raise ``ConflictError``
(409) naming the colliding persona BEFORE writing anything; migration
0099's unique index is the DB-level backstop for the race
between two concurrent requests that check can't see by itself — a
violation there is caught (``raise_on_persona_name_conflict``) and
translated into the exact same ``ConflictError`` shape, never a raw
``IntegrityError``.
"""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.constants import TOOL_CALL_HARD_LIMIT_MAX, TOOL_FAILURE_RETRY_LIMIT_MAX
from backend.db.constants import AdminActionStatus, AdminActionType
from backend.db.models.automations import Automation, AutomationInstance, AutomationStep
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.groups import GroupMember, GroupPersona
from backend.db.models.identity import User
from backend.db.models.personas import (
    Persona,
    PersonaAutomation,
    PersonaServer,
    PersonaSkill,
    UserPersona,
)
from backend.mcp_client.mutating import infer_mutating
from backend.schemas.personas import (
    PersonaAttachableSkill,
    PersonaAutomationSummary,
    PersonaCreate,
    PersonaListItem,
    PersonaPatch,
    PersonaResponse,
    PersonaSkillSummary,
    ToolCallLimitError,
    ToolCallLimitErrorCode,
)
from backend.services import automation_approval_sync as approval_sync
from backend.services import model_settings
from backend.services._automations_persona_steps import StepRef, persona_skill_issues
from backend.services._automations_shared import integrity_error_constraint_name
from backend.services._dev_seed import (
    DEV_SSO_SUBJECT,
    dev_auth_bypass_enabled,
)
from backend.services._persona_scope import is_personal_skill, skill_is_shared
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action

# Mirror the index name exactly — the DB-level backstop for the race two
# concurrent create/update calls can't see via the plain SELECT in
# `check_persona_name_unique` below.
NAME_UNIQUE_INDEX = "ix_personas_name_lower_unique"


def _tool_call_limit_error(
    code: ToolCallLimitErrorCode, field: str, message: str
) -> ValidationError:
    """A 422 refusing a persona's tool-call limits, with the
    structured detail the REST adapter returns (``ToolCallLimitError``:
    ``{code, field, message}``) — the client maps it by ``code`` and shows it
    under ``field``. The message is the exception's text, so the Admin
    Assistant's refusal reads the same sentence."""
    return ValidationError(
        message,
        detail=ToolCallLimitError(code=code, field=field, message=message).model_dump(),  # type: ignore[arg-type]
    )


def validate_tool_call_limits(
    hard: int | None,
    soft: int | None,
    automation_hard: int | None = None,
    failure_limit: int | None = None,
) -> None:
    """Refuse tool-call limits that break the rules of the tool-call limits
    (``ValidationError``, 422, a ``ToolCallLimitError`` detail). ``None`` is
    always valid for the hard limits (off = unlimited) and the soft one (never
    ask). A hard limit, chat or automation, is within 1..
    ``TOOL_CALL_HARD_LIMIT_MAX``; the soft limit is within the same range, and
    below the chat hard limit when one is set; the failure limit (never off) is within
    1..``TOOL_FAILURE_RETRY_LIMIT_MAX``. The same rules as migration
    0147's CHECKs — checked here first so a refusal is a clear 422, not a 500."""
    if hard is not None and not 1 <= hard <= TOOL_CALL_HARD_LIMIT_MAX:
        raise _tool_call_limit_error(
            "hard_limit_out_of_range",
            "tool_call_hard_limit",
            f"The hard limit must be between 1 and {TOOL_CALL_HARD_LIMIT_MAX} tool calls, or off.",
        )
    if automation_hard is not None and not 1 <= automation_hard <= TOOL_CALL_HARD_LIMIT_MAX:
        raise _tool_call_limit_error(
            "automation_limit_out_of_range",
            "automation_tool_call_hard_limit",
            f"The automation step limit must be between 1 and {TOOL_CALL_HARD_LIMIT_MAX} "
            "tool calls, or off.",
        )
    if failure_limit is not None and not 1 <= failure_limit <= TOOL_FAILURE_RETRY_LIMIT_MAX:
        raise _tool_call_limit_error(
            "failure_limit_out_of_range",
            "tool_failure_retry_limit",
            "Failed tool calls in a row before the answer stops must be between 1 and "
            f"{TOOL_FAILURE_RETRY_LIMIT_MAX}.",
        )
    if soft is None:
        return
    if not 1 <= soft <= TOOL_CALL_HARD_LIMIT_MAX:
        raise _tool_call_limit_error(
            "soft_limit_out_of_range",
            "tool_call_soft_limit",
            f"Ask to continue after between 1 and {TOOL_CALL_HARD_LIMIT_MAX} tool calls, "
            "or leave it empty to never ask.",
        )
    if hard is not None and soft >= hard:
        raise _tool_call_limit_error(
            "soft_limit_not_below_hard",
            "tool_call_soft_limit",
            f"Ask to continue after fewer tool calls than the hard limit ({hard}).",
        )


async def check_persona_name_unique(
    db: AsyncSession,
    name: str,
    *,
    exclude_persona_id: UUID | None = None,
) -> None:
    """Raise ``ConflictError`` (HTTP 409) if some OTHER persona in the same
    scope already has this name, case-insensitively and
    whitespace-insensitively (decided 2026-09-15: two personas
    named alike are indistinguishable to users and to ``consult_persona``'s
    enum). ``exclude_persona_id`` lets
    ``update_persona`` leave a persona's OWN row out of its own collision
    check (renaming "Finance" to "finance" on the same row is not a
    conflict).

    Normalises with ``lower(btrim(...))`` on BOTH sides — matching migration 0099's index
    expression exactly, so a
    stored name with incidental leading/trailing whitespace can never
    coexist with its trimmed twin. Every caller here still passes an
    already-``.strip()``ped
    ``name``; the ``btrim`` on the incoming value is therefore redundant
    for THIS module's own callers but kept for symmetry with the column
    side and so a future caller that forgets to strip degrades safely
    rather than silently comparing wrong.

    This is the PRIMARY gate — migration 0099's unique index
    is the backstop for the race between two concurrent requests this
    SELECT-then-INSERT check can't see by itself; see
    ``raise_on_persona_name_conflict`` below for where that backstop is
    translated into the same ``ConflictError`` shape.
    """
    normalized = func.lower(func.btrim(name))
    stmt = select(Persona).where(func.lower(func.btrim(Persona.name)) == normalized)
    if exclude_persona_id is not None:
        stmt = stmt.where(Persona.id != exclude_persona_id)
    existing = (await db.execute(stmt)).scalars().first()
    if existing is not None:
        raise ConflictError(
            f"A persona named {existing.name!r} already exists — persona names "
            "must be unique, regardless of letter case."
        )


def raise_on_persona_name_conflict(exc: IntegrityError, name: str) -> None:
    """Translate a race-lost name-index violation (migration
    0099's) into the same ``ConflictError`` ``check_persona_name_unique``
    raises when it sees the collision up front — the DB index is the
    backstop for two concurrent create/update calls racing past that
    SELECT; re-raises any OTHER ``IntegrityError`` unchanged."""
    constraint = integrity_error_constraint_name(exc)
    if constraint == NAME_UNIQUE_INDEX:
        raise ConflictError(
            f"A persona named {name!r} already exists — persona names must be "
            "unique, regardless of letter case."
        ) from exc
    raise exc


async def _resolve_skill_classification(db: AsyncSession, tools: list[SkillTool]) -> bool:
    """Persona-row-level resolved classification: ``False`` (read-only)
    only when EVERY declared tool resolves read-only; ``True`` (read/write)
    if any tool resolves mutating OR stays unclassified — the same
    fail-safe posture as dispatch's own ``mutating is not False`` checks
    (e.g. the automation autonomy ceiling gate)."""
    for tool in tools:
        resolved = tool.mutating
        if resolved is None:
            resolved = await infer_mutating(db, tool.mcp_server_id, tool.mcp_tool)
        if resolved is not False:
            return True
    return False


async def _build_skill_summaries(
    db: AsyncSession, persona_id: UUID, skills: list[Skill]
) -> list[PersonaSkillSummary]:
    """Build ``PersonaSkillSummary`` rows for *skills*, all attached to
    *persona_id* — batches the "also in" lookup and the server-name
    resolution across the whole set rather than one query per skill."""
    if not skills:
        return []

    skill_ids = [s.id for s in skills]

    also_in_result = await db.execute(
        select(PersonaSkill.skill_id, Persona.name)
        .join(Persona, PersonaSkill.persona_id == Persona.id)
        .where(
            PersonaSkill.skill_id.in_(skill_ids),
            PersonaSkill.persona_id != persona_id,
        )
    )
    also_in_by_skill: dict[UUID, list[str]] = {}
    for skill_id, other_name in also_in_result.all():
        also_in_by_skill.setdefault(skill_id, []).append(other_name)

    server_ids = {t.mcp_server_id for s in skills for t in s.declared_tools}
    servers_by_id: dict[UUID, McpServer] = {}
    if server_ids:
        servers_result = await db.execute(select(McpServer).where(McpServer.id.in_(server_ids)))
        servers_by_id = {srv.id: srv for srv in servers_result.scalars().all()}

    summaries: list[PersonaSkillSummary] = []
    for skill in skills:
        mutating = await _resolve_skill_classification(db, skill.declared_tools)
        server_names = sorted(
            {
                servers_by_id[t.mcp_server_id].display_name
                for t in skill.declared_tools
                if t.mcp_server_id in servers_by_id
            }
        )
        summaries.append(
            PersonaSkillSummary(
                id=skill.id,
                display_name=skill.display_name,
                tool_count=len(skill.declared_tools),
                server_names=server_names,
                mutating=mutating,
                also_in=sorted(also_in_by_skill.get(skill.id, [])),
            )
        )
    return summaries


async def _build_automation_summaries(
    db: AsyncSession, blueprints: list[Automation]
) -> list[PersonaAutomationSummary]:
    """Build ``PersonaAutomationSummary`` rows for *blueprints* — batches the
    per-blueprint instance count across the whole set rather than one query
    per blueprint (mirrors ``_build_skill_summaries``'s own batching)."""
    if not blueprints:
        return []
    blueprint_ids = [b.id for b in blueprints]
    counts_result = await db.execute(
        select(AutomationInstance.blueprint_id, func.count(AutomationInstance.id))
        .where(AutomationInstance.blueprint_id.in_(blueprint_ids))
        .group_by(AutomationInstance.blueprint_id)
    )
    counts_by_blueprint = dict(counts_result.all())
    return [
        PersonaAutomationSummary(
            id=b.id,
            display_name=b.display_name,
            published=b.published,
            instance_count=counts_by_blueprint.get(b.id, 0),
        )
        for b in blueprints
    ]


async def _connected_user_counts(db: AsyncSession, persona_ids: list[UUID]) -> dict[UUID, int]:
    """Distinct users connected per persona, directly (``user_personas``) or through a
     group (``group_personas``), in one
     grouped query. The dev-bypass seed user is not counted while
     ``DEV_AUTH_BYPASS`` is off — it is hidden from every admin surface then
    so a count including it would name a user the admin can
     find nowhere. ``is_distinct_from`` so a NULL ``sso_subject`` (every
     local account) is never excluded."""
    if not persona_ids:
        return {}
    direct = select(UserPersona.persona_id, UserPersona.user_id).where(
        UserPersona.persona_id.in_(persona_ids)
    )
    via_groups = (
        select(GroupPersona.persona_id, GroupMember.user_id)
        .join(GroupMember, GroupMember.group_id == GroupPersona.group_id)
        .where(GroupPersona.persona_id.in_(persona_ids))
    )
    connected = direct.union(via_groups).subquery()
    stmt = (
        select(connected.c.persona_id, func.count(User.id))
        .join(User, User.id == connected.c.user_id)
        .group_by(connected.c.persona_id)
    )
    if not dev_auth_bypass_enabled():
        stmt = stmt.where(User.sso_subject.is_distinct_from(DEV_SSO_SUBJECT))
    return dict((await db.execute(stmt)).all())


async def _employee_automation_counts(db: AsyncSession, persona_ids: list[UUID]) -> dict[UUID, int]:
    """Employees' OWN automations per persona — what deleting
    the persona deletes with it (``automations.persona_id`` ON DELETE
    CASCADE). A number only, never an owner or a name. The dev-bypass seed
    user's are left out while ``DEV_AUTH_BYPASS`` is off, like
    ``_connected_user_counts``."""
    if not persona_ids:
        return {}
    stmt = (
        select(Automation.persona_id, func.count(Automation.id))
        .join(User, User.id == Automation.user_id)
        .where(Automation.persona_id.in_(persona_ids))
        .group_by(Automation.persona_id)
    )
    if not dev_auth_bypass_enabled():
        stmt = stmt.where(User.sso_subject.is_distinct_from(DEV_SSO_SUBJECT))
    return dict((await db.execute(stmt)).all())


async def _server_counts(db: AsyncSession, persona_ids: list[UUID]) -> dict[UUID, int]:
    """``persona_servers`` rows per persona —
    attached servers, disabled ones included — in one grouped query."""
    if not persona_ids:
        return {}
    rows = await db.execute(
        select(PersonaServer.persona_id, func.count())
        .where(PersonaServer.persona_id.in_(persona_ids))
        .group_by(PersonaServer.persona_id)
    )
    return dict(rows.all())


async def _persona_detail(db: AsyncSession, persona: Persona) -> PersonaResponse:
    ps_result = await db.execute(
        select(PersonaSkill)
        .where(PersonaSkill.persona_id == persona.id)
        .order_by(PersonaSkill.created_at, PersonaSkill.id)
    )
    persona_skills = list(ps_result.scalars().all())
    skill_ids = [ps.skill_id for ps in persona_skills]

    # Excludes PERSONAL skills
    # — the persona detail's attached-skills view is an admin surface:
    # personal skills are hidden from every admin surface entirely. They
    # have no `persona_skills` row, so this is defence in depth.
    skills_by_id: dict[UUID, Skill] = {}
    if skill_ids:
        skills_result = await db.execute(
            select(Skill)
            .where(Skill.id.in_(skill_ids), skill_is_shared())
            .options(selectinload(Skill.declared_tools))
        )
        skills_by_id = {s.id: s for s in skills_result.scalars().all()}

    # Preserve attachment order; silently skip a dangling reference (should
    # never happen — the FK CASCADEs — but stay defensive rather than 500).
    ordered_skills = [skills_by_id[sid] for sid in skill_ids if sid in skills_by_id]
    skill_summaries = await _build_skill_summaries(db, persona.id, ordered_skills)

    # persona_automations wired: every blueprint
    # attached to this persona, in attachment order (mirrors the skills
    # side's ordering convention above).
    pa_result = await db.execute(
        select(PersonaAutomation)
        .where(PersonaAutomation.persona_id == persona.id)
        .order_by(PersonaAutomation.created_at, PersonaAutomation.id)
    )
    persona_automations = list(pa_result.scalars().all())
    automation_ids = [pa.automation_id for pa in persona_automations]
    blueprints_by_id: dict[UUID, Automation] = {}
    if automation_ids:
        blueprints_result = await db.execute(
            select(Automation).where(Automation.id.in_(automation_ids))
        )
        blueprints_by_id = {b.id: b for b in blueprints_result.scalars().all()}
    # Preserve attachment order; silently skip a dangling reference (should
    # never happen — the FK CASCADEs — but stay defensive rather than 500),
    # mirroring ordered_skills above.
    ordered_blueprints = [
        blueprints_by_id[aid] for aid in automation_ids if aid in blueprints_by_id
    ]
    automation_summaries = await _build_automation_summaries(db, ordered_blueprints)

    connected_counts = await _connected_user_counts(db, [persona.id])
    server_counts = await _server_counts(db, [persona.id])
    employee_automation_counts = await _employee_automation_counts(db, [persona.id])

    return PersonaResponse(
        id=persona.id,
        name=persona.name,
        description=persona.description,
        prompt=persona.prompt,
        icon_url=persona.icon_url,
        models=await model_settings.load_list(db, model_settings.SettingOwner.persona(persona.id)),
        check_models=await model_settings.load_list(
            db, model_settings.SettingOwner.persona_check(persona.id)
        ),
        enabled=persona.enabled,
        tool_call_hard_limit=persona.tool_call_hard_limit,
        tool_call_soft_limit=persona.tool_call_soft_limit,
        automation_tool_call_hard_limit=persona.automation_tool_call_hard_limit,
        tool_failure_retry_limit=persona.tool_failure_retry_limit,
        created_at=persona.created_at,
        updated_at=persona.updated_at,
        connected_user_count=connected_counts.get(persona.id, 0),
        server_count=server_counts.get(persona.id, 0),
        employee_automation_count=employee_automation_counts.get(persona.id, 0),
        skills=skill_summaries,
        automations=automation_summaries,
    )


async def list_personas() -> list[PersonaListItem]:
    """List personas, with skill/automation/connection counts for the list
    rail.

    ``skill_count`` excludes PERSONAL skills so the rail count matches
    ``get_persona``'s detail view (``_persona_detail`` excludes them too).
    """
    async with session() as db:
        stmt = select(Persona).order_by(Persona.created_at, Persona.id)
        personas = list((await db.execute(stmt)).scalars().all())
        connected_counts = await _connected_user_counts(db, [p.id for p in personas])
        server_counts = await _server_counts(db, [p.id for p in personas])
        employee_automation_counts = await _employee_automation_counts(db, [p.id for p in personas])
        model_lists = await model_settings.load_lists_many(db, "persona", [p.id for p in personas])
        check_lists = await model_settings.load_lists_many(
            db, "persona_check", [p.id for p in personas]
        )

        counts_result = await db.execute(
            select(PersonaSkill.persona_id, func.count(PersonaSkill.id))
            .join(Skill, PersonaSkill.skill_id == Skill.id)
            .where(skill_is_shared())
            .group_by(PersonaSkill.persona_id)
        )
        skill_counts = dict(counts_result.all())

        # persona_automations wired.
        automation_counts_result = await db.execute(
            select(PersonaAutomation.persona_id, func.count(PersonaAutomation.id)).group_by(
                PersonaAutomation.persona_id
            )
        )
        automation_counts = dict(automation_counts_result.all())

        return [
            PersonaListItem(
                id=p.id,
                name=p.name,
                description=p.description,
                prompt=p.prompt,
                icon_url=p.icon_url,
                models=model_lists[p.id],
                check_models=check_lists[p.id],
                enabled=p.enabled,
                tool_call_hard_limit=p.tool_call_hard_limit,
                tool_call_soft_limit=p.tool_call_soft_limit,
                automation_tool_call_hard_limit=p.automation_tool_call_hard_limit,
                tool_failure_retry_limit=p.tool_failure_retry_limit,
                skill_count=skill_counts.get(p.id, 0),
                automation_count=automation_counts.get(p.id, 0),
                connected_user_count=connected_counts.get(p.id, 0),
                server_count=server_counts.get(p.id, 0),
                employee_automation_count=employee_automation_counts.get(p.id, 0),
                created_at=p.created_at,
            )
            for p in personas
        ]


async def get_persona(persona_id: UUID) -> PersonaResponse:
    """Return one persona's full detail.

    Raises ``NotFoundError`` (HTTP 404) if no persona with ``persona_id``
    exists.
    """
    async with session() as db:
        persona = await db.get(Persona, persona_id)
        if persona is None:
            raise NotFoundError("Persona not found")
        return await _persona_detail(db, persona)


async def list_attachable_skills(persona_id: UUID) -> list[PersonaAttachableSkill]:
    """The full shared-library skill catalog, resolved relative to
    ``persona_id`` — backs the attach-skills panel. See
    ``PersonaAttachableSkill``'s docstring.

    Raises ``NotFoundError`` (HTTP 404) if no persona with ``persona_id``
    exists.
    """
    async with session() as db:
        persona = await db.get(Persona, persona_id)
        if persona is None:
            raise NotFoundError("Persona not found")

        # Excludes PERSONAL skills — the
        # attach-skills admin surface must never offer one as a candidate.
        skills_result = await db.execute(
            select(Skill)
            .where(skill_is_shared())
            .options(selectinload(Skill.declared_tools))
            .order_by(Skill.display_name)
        )
        skills = list(skills_result.scalars().all())
        if not skills:
            return []

        skill_ids = [s.id for s in skills]

        attached_result = await db.execute(
            select(PersonaSkill.skill_id).where(PersonaSkill.persona_id == persona_id)
        )
        attached_ids = {row[0] for row in attached_result.all()}

        other_result = await db.execute(
            select(PersonaSkill.skill_id, Persona.name)
            .join(Persona, PersonaSkill.persona_id == Persona.id)
            .where(
                PersonaSkill.skill_id.in_(skill_ids),
                PersonaSkill.persona_id != persona_id,
            )
        )
        other_by_skill: dict[UUID, list[str]] = {}
        for skill_id, other_name in other_result.all():
            other_by_skill.setdefault(skill_id, []).append(other_name)

        server_ids = {t.mcp_server_id for s in skills for t in s.declared_tools}
        servers_by_id: dict[UUID, McpServer] = {}
        if server_ids:
            servers_result = await db.execute(select(McpServer).where(McpServer.id.in_(server_ids)))
            servers_by_id = {srv.id: srv for srv in servers_result.scalars().all()}

        out: list[PersonaAttachableSkill] = []
        for skill in skills:
            mutating = await _resolve_skill_classification(db, skill.declared_tools)
            server_names = sorted(
                {
                    servers_by_id[t.mcp_server_id].display_name
                    for t in skill.declared_tools
                    if t.mcp_server_id in servers_by_id
                }
            )
            tool_names = sorted({t.mcp_tool for t in skill.declared_tools})
            out.append(
                PersonaAttachableSkill(
                    id=skill.id,
                    display_name=skill.display_name,
                    tool_count=len(skill.declared_tools),
                    server_names=server_names,
                    tool_names=tool_names,
                    mutating=mutating,
                    attached=skill.id in attached_ids,
                    other_personas=sorted(other_by_skill.get(skill.id, [])),
                )
            )
        return out


async def create_persona(actor: Actor, body: PersonaCreate) -> PersonaResponse:
    """Create a new persona (see the module docstring's "Create
    semantics" note).

    Raises ``ValidationError`` (HTTP 422) when ``name`` is blank or the
    ``models`` list breaks a ``backend.services.model_settings`` rule (empty,
    an unknown model or chain, a repeated entry). Raises
    ``ConflictError`` (HTTP 409) when another shared persona
    already has this name, case-insensitively — see
    ``check_persona_name_unique``. The name check runs AFTER the model
    validation: a create that is BOTH
    name-colliding AND model-dangling returns 422, not 409.
    """
    name = body.name.strip()
    if not name:
        raise ValidationError("name must not be blank")
    validate_tool_call_limits(
        body.tool_call_hard_limit,
        body.tool_call_soft_limit,
        body.automation_tool_call_hard_limit,
        body.tool_failure_retry_limit,
    )

    async with session() as db:
        setting = await model_settings.validate(
            db, body.models, field=model_settings.PERSONA_MODELS_FIELD, required=True
        )
        check_setting = await model_settings.validate(
            db, body.check_models, field=model_settings.PERSONA_CHECK_MODELS_FIELD
        )
        await check_persona_name_unique(db, name)

        persona = Persona(
            name=name,
            description=body.description,
            prompt=body.prompt,
            icon_url=body.icon_url,
            enabled=body.enabled,
            tool_call_hard_limit=body.tool_call_hard_limit,
            tool_call_soft_limit=body.tool_call_soft_limit,
            tool_failure_retry_limit=body.tool_failure_retry_limit,
            # An explicit "off" must insert NULL: the ORM leaves a None-valued
            # column out of the INSERT, and the column's server default (50)
            # would fill it.
            automation_tool_call_hard_limit=(
                body.automation_tool_call_hard_limit
                if body.automation_tool_call_hard_limit is not None
                else sa.null()
            ),
        )
        try:
            async with db.begin_nested():
                db.add(persona)
                await db.flush()
        except IntegrityError as e:
            raise_on_persona_name_conflict(e, name)
            raise
        await model_settings.persist(db, model_settings.SettingOwner.persona(persona.id), setting)
        if check_setting.entries:
            await model_settings.persist(
                db, model_settings.SettingOwner.persona_check(persona.id), check_setting
            )
        await db.commit()
        await db.refresh(persona)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.PERSONA_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "id": str(persona.id),
                "name": name,
                **body.model_dump(exclude={"name"}, mode="json"),
            },
            tables_written=["personas", "persona_model_entries", "persona_check_model_entries"]
            if check_setting.entries
            else ["personas", "persona_model_entries"],
        )
        return await _persona_detail(db, persona)


async def update_persona(actor: Actor, persona_id: UUID, patch: PersonaPatch) -> PersonaResponse:
    """Partially update a persona.

    Only fields present on ``patch`` are applied (``exclude_unset``).
    Raises ``NotFoundError`` (HTTP 404) if ``persona_id`` doesn't exist.
    Raises ``ValidationError`` (HTTP 400) when ``models`` or ``enabled`` is
    explicitly sent as ``null`` (a persona always needs a model); (HTTP 422)
    when a sent ``models`` list breaks a ``backend.services.model_settings``
    rule (empty, an unknown model or chain, a repeated entry).
    Raises ``ConflictError`` (HTTP 409) when ``name``
    is supplied and some OTHER persona already has it, case-insensitively —
    see ``check_persona_name_unique``. Renaming a persona to a case-variant
    of its OWN current name (``"Finance"`` -> ``"finance"``) is not a
    conflict. The name check runs AFTER the model validation, as in ``create_persona``.
    """
    async with session() as db:
        persona = await db.get(Persona, persona_id)
        if persona is None:
            raise NotFoundError("Persona not found")

        updates = patch.model_dump(exclude_unset=True)

        if "name" in updates:
            stripped = (updates["name"] or "").strip()
            if not stripped:
                raise ValidationError("name must not be blank")
            updates["name"] = stripped

        # models may not be cleared to null: a persona always needs a model
        # (PersonaCreate.models is required for the same reason) — every
        # skill it offers without its own override runs on it. An empty list
        # is refused by the shared validation (422 `empty_list`).
        if "models" in updates and updates["models"] is None:
            raise ValidationError("models must not be null", status_code=400)
        if "check_models" in updates and updates["check_models"] is None:
            raise ValidationError(
                "check_models must not be null (send [] to turn the answer check off)",
                status_code=400,
            )
        if "enabled" in updates and updates["enabled"] is None:
            raise ValidationError("enabled must not be null", status_code=400)
        if "tool_failure_retry_limit" in updates and updates["tool_failure_retry_limit"] is None:
            raise ValidationError("tool_failure_retry_limit must not be null", status_code=400)

        # The tool-call limits are checked on their
        # EFFECTIVE post-patch values — a patch of one is checked against the
        # stored other (lowering the hard limit below a stored soft one is
        # refused, never silently clears it). An explicit null clears a limit
        # (hard: off = unlimited; soft: never ask); an omitted key leaves it.
        if (
            "tool_call_hard_limit" in updates
            or "tool_call_soft_limit" in updates
            or "automation_tool_call_hard_limit" in updates
            or "tool_failure_retry_limit" in updates
        ):
            validate_tool_call_limits(
                updates.get("tool_call_hard_limit", persona.tool_call_hard_limit),
                updates.get("tool_call_soft_limit", persona.tool_call_soft_limit),
                updates.get(
                    "automation_tool_call_hard_limit", persona.automation_tool_call_hard_limit
                ),
                updates.get("tool_failure_retry_limit", persona.tool_failure_retry_limit),
            )

        # `personas.prompt` is NOT NULL — an explicit null
        # clears it, stored as "" (the "not set" state).
        if "prompt" in updates and updates["prompt"] is None:
            updates["prompt"] = ""

        # The model list is checked whole by the shared
        # service; it is not a column on the persona's row.
        owner = model_settings.SettingOwner.persona(persona_id)
        updates.pop("models", None)
        updates.pop("check_models", None)
        check_owner = model_settings.SettingOwner.persona_check(persona_id)
        check_setting = (
            await model_settings.validate(
                db, patch.check_models, field=model_settings.PERSONA_CHECK_MODELS_FIELD
            )
            if patch.check_models is not None
            else None
        )
        setting = (
            await model_settings.validate(
                db, patch.models, field=model_settings.PERSONA_MODELS_FIELD, required=True
            )
            if patch.models is not None
            else None
        )

        if "name" in updates:
            await check_persona_name_unique(
                db,
                updates["name"],
                exclude_persona_id=persona_id,
            )

        # Captured BEFORE the savepoint, never
        # read off `persona` in the `except` below. `begin_nested()`
        # rolling back on the IntegrityError EXPIRES every attribute on
        # `persona` (a real ORM refresh on next access) — reading
        # `persona.name` from inside a bare `except` frame, outside
        # SQLAlchemy's greenlet context, raises `MissingGreenlet` (HTTP
        # 500) instead of the `ConflictError` this whole backstop exists
        # to produce.
        current_name = persona.name

        try:
            async with db.begin_nested():
                for field, value in updates.items():
                    setattr(persona, field, value)
                await db.flush()
        except IntegrityError as e:
            raise_on_persona_name_conflict(e, updates.get("name", current_name))
            raise
        if setting is not None:
            await model_settings.persist(db, owner, setting)
        if check_setting is not None:
            await model_settings.persist(db, check_owner, check_setting)

        await db.commit()
        await db.refresh(persona)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.PERSONA_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "id": str(persona_id),
                **patch.model_dump(exclude_unset=True, mode="json"),
            },
            tables_written=[
                "personas",
                *(["persona_model_entries"] if setting is not None else []),
                *(["persona_check_model_entries"] if check_setting is not None else []),
            ],
        )
        return await _persona_detail(db, persona)


async def delete_persona(actor: Actor, persona_id: UUID) -> None:
    """Delete a persona. Never refused — see the module docstring's
    "Delete semantics" note. Deleting a persona deletes the personal skills
    taught on it too (``skills.owner_persona_id`` ON DELETE CASCADE).

    Raises ``NotFoundError`` (HTTP 404) when the persona does not exist.
    """
    async with session() as db:
        persona = await db.get(Persona, persona_id)
        if persona is None:
            raise NotFoundError("Persona not found")

        tables_written = ["personas", "persona_skills", "user_personas", "skills"]

        # persona_skills / persona_servers / persona_automations /
        # user_personas / conversation_personas rows cascade via their FKs — the attached
        # shared skills and blueprints themselves are untouched.
        attached_blueprints = list(
            (
                await db.execute(
                    select(PersonaAutomation.automation_id).where(
                        PersonaAutomation.persona_id == persona_id
                    )
                )
            )
            .scalars()
            .all()
        )
        await db.delete(persona)
        await db.flush()
        # A deleted persona is a detach from every blueprint it offered.
        cleared = [
            c
            for blueprint_id in attached_blueprints
            for c in await approval_sync.clear_unreachable_for_blueprint(db, blueprint_id)
        ]
        await db.commit()
        approval_sync.audit(cleared, reason=approval_sync.REASON_TOOL_REMOVED)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.PERSONA_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"deleted_id": str(persona_id)},
            tables_written=tables_written,
        )


async def attach_skill_to_persona(
    actor: Actor, persona_id: UUID, skill_id: UUID
) -> PersonaSkillSummary:
    """Attach a skill to a persona. Idempotent — see the module docstring's
    "Attach idempotency" note.

    Raises ``NotFoundError`` (HTTP 404) if ``persona_id`` doesn't exist.
    Raises ``ValidationError`` (HTTP 400) if ``skill_id`` doesn't exist
    (a personal skill reads as unknown).
    """
    async with session() as db:
        persona = await db.get(Persona, persona_id)
        if persona is None:
            raise NotFoundError("Persona not found")

        # populate_existing=True: without it, AsyncSession.get() skips
        # re-querying (and so skips applying `options`) whenever the row is
        # already in the session's identity map — e.g. a caller/test that
        # created the skill on this same session — which would leave
        # `declared_tools` unloaded and crash on access (MissingGreenlet).
        # See backend/services/skills.py::get_skill for the same fix.
        skill = await db.get(
            Skill,
            skill_id,
            options=[selectinload(Skill.declared_tools)],
            populate_existing=True,
        )
        # A PERSONAL skill reads as "not
        # found" here too — hidden from admins entirely, indistinguishable
        # from a skill id that doesn't exist.
        if skill is None or await is_personal_skill(db, skill.id):
            raise ValidationError(f"Skill '{skill_id}' not found", status_code=400)

        existing_result = await db.execute(
            select(PersonaSkill).where(
                PersonaSkill.persona_id == persona_id, PersonaSkill.skill_id == skill_id
            )
        )
        if existing_result.scalar_one_or_none() is not None:
            # No-op: already attached, nothing changed, no audit row.
            summaries = await _build_skill_summaries(db, persona_id, [skill])
            return summaries[0]

        db.add(PersonaSkill(persona_id=persona_id, skill_id=skill_id))
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.PERSONA_SKILL_ATTACHED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"persona_id": str(persona_id), "skill_id": str(skill_id)},
            tables_written=["persona_skills"],
        )
        summaries = await _build_skill_summaries(db, persona_id, [skill])
        return summaries[0]


async def detach_skill_from_persona(actor: Actor, persona_id: UUID, skill_id: UUID) -> None:
    """Detach a skill from a persona. Removes only the ``persona_skills``
    attachment row — the skill itself stays in the shared library and in
    any other persona using it.

    Raises ``NotFoundError`` (HTTP 404) if ``persona_id`` doesn't exist, or
    if the skill is not currently attached to it — including a PERSONAL
    skill: a personal skill
    never has a ``persona_skills`` row (it lives on its home persona via
    ``skills.owner_persona_id``), so it reads as "not attached" here like
    every other admin surface.
    """
    async with session() as db:
        persona = await db.get(Persona, persona_id)
        if persona is None:
            raise NotFoundError("Persona not found")

        result = await db.execute(
            select(PersonaSkill)
            .join(Skill, Skill.id == PersonaSkill.skill_id)
            .where(
                PersonaSkill.persona_id == persona_id,
                PersonaSkill.skill_id == skill_id,
                skill_is_shared(),
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise NotFoundError("This skill is not attached to this persona")

        await db.delete(row)
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.PERSONA_SKILL_DETACHED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"persona_id": str(persona_id), "skill_id": str(skill_id)},
            tables_written=["persona_skills"],
        )


async def attach_automation_to_persona(
    actor: Actor, persona_id: UUID, blueprint_id: UUID
) -> PersonaAutomationSummary:
    """Attach an automation blueprint to a persona.
    Idempotent — mirrors ``attach_skill_to_persona``'s "Attach idempotency"
    note: re-attaching an already-attached blueprint is a no-op, not a 409.

    Raises ``NotFoundError`` (HTTP 404) if ``persona_id`` doesn't exist.
    Raises ``ValidationError`` (HTTP 400) if ``blueprint_id`` doesn't name an
    admin-authored (``user_id IS NULL``) blueprint — an unknown id and a
    PRIVATE (employee-owned) automation are indistinguishable here, same
    posture as every other admin route in this domain
    (``automation_blueprints_admin.py::_load_admin_blueprint``).

    The target must be admin-authored (``user_id IS NULL``); a bare
    ``db.get`` with no ownership check would let an admin attach an
    EMPLOYEE's PRIVATE automation to a persona. Its ``display_name`` would
    then be readable back through ``GET /api/admin/personas/{id}`` and the
    ``get_persona`` tool, and the attachment itself would be meaningless (a
    persona's automations are a SHARED offering; a private automation
    belongs to exactly one user and can never appear on the employee
    blueprint list, ``list_available_blueprints``'s ``user_id IS NULL``
    filter). Attaching
    an UNPUBLISHED admin blueprint is still allowed — a real authoring
    state, distinct from the private-ownership case this closes — nothing
    here inspects ``published``.
    """
    async with session() as db:
        persona = await db.get(Persona, persona_id)
        if persona is None:
            raise NotFoundError("Persona not found")
        blueprint = await db.get(Automation, blueprint_id)
        if blueprint is None or blueprint.user_id is not None:
            raise ValidationError(f"Automation '{blueprint_id}' not found", status_code=400)

        # The blueprint's steps run as the persona
        # an owner reaches it through, so this persona must offer each
        # library_skill step's skill — 422 naming the step and skill.
        steps = (
            await db.execute(
                select(AutomationStep.id, AutomationStep.block_id, AutomationStep.position).where(
                    AutomationStep.automation_id == blueprint_id
                )
            )
        ).all()
        issues = await persona_skill_issues(
            db,
            steps=[StepRef(step_id=i, block_id=b, position=p) for i, b, p in steps],
            personas=[(persona.id, persona.name)],
        )
        if issues:
            raise ValidationError(" ".join(issue.message for issue in issues), status_code=422)

        existing_result = await db.execute(
            select(PersonaAutomation).where(
                PersonaAutomation.persona_id == persona_id,
                PersonaAutomation.automation_id == blueprint_id,
            )
        )
        if existing_result.scalar_one_or_none() is not None:
            # No-op: already attached, nothing changed, no audit row.
            summaries = await _build_automation_summaries(db, [blueprint])
            return summaries[0]

        db.add(PersonaAutomation(persona_id=persona_id, automation_id=blueprint_id))
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.PERSONA_AUTOMATION_ATTACHED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"persona_id": str(persona_id), "blueprint_id": str(blueprint_id)},
            tables_written=["persona_automations"],
        )
        summaries = await _build_automation_summaries(db, [blueprint])
        return summaries[0]


async def detach_automation_from_persona(
    actor: Actor, persona_id: UUID, blueprint_id: UUID
) -> None:
    """Detach an automation blueprint from a persona.
    Removes only the ``persona_automations`` attachment row — the blueprint
    itself is untouched. The link governs: once no persona a
    user is connected to offers the blueprint, they can no longer see it to
    enable it, and an instance they already have is refused at its next run
    (``run_graph``) until they reach it through a persona again.

    Raises ``NotFoundError`` (HTTP 404) if ``persona_id`` doesn't exist, or
    if the blueprint is not currently attached to it.
    """
    async with session() as db:
        persona = await db.get(Persona, persona_id)
        if persona is None:
            raise NotFoundError("Persona not found")

        result = await db.execute(
            select(PersonaAutomation).where(
                PersonaAutomation.persona_id == persona_id,
                PersonaAutomation.automation_id == blueprint_id,
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise NotFoundError("This automation is not attached to this persona")

        await db.delete(row)
        await db.flush()
        # The enablers' approvals of a tool no persona the blueprint is still
        # attached to reaches go, in this same transaction.
        cleared = await approval_sync.clear_unreachable_for_blueprint(db, blueprint_id)
        await db.commit()
        approval_sync.audit(cleared, reason=approval_sync.REASON_TOOL_REMOVED)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.PERSONA_AUTOMATION_DETACHED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"persona_id": str(persona_id), "blueprint_id": str(blueprint_id)},
            tables_written=["persona_automations"],
        )
