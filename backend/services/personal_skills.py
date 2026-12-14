"""Service layer for employee-authored PERSONAL skills ("Teach a skill";
re-homed onto the persona a skill is taught on, superseding the
private "My skills" persona).

Deliberately a SEPARATE module from ``backend/services/skills.py`` (the
admin Skills domain): personal skills are owner-only (never touched by an
admin route — "hidden from admins entirely"), and the wire
shapes differ (``backend.schemas.personal_skills``).

**Where a personal skill lives.** A personal skill belongs to
one user (``skills.owner_user_id``) and to exactly one SHARED persona — the
persona it was taught on, its *home persona* (``skills.owner_persona_id``).
It never has a ``persona_skills`` row, so no reader of ``persona_skills``
can leak it to a colleague or an admin; the access predicates
(``backend.services._rbac_enforce._offers_query`` and friends) add the
caller's OWN personal skills deliberately: a user reaches one iff they own
it AND currently reach its home persona (connected and enabled). Losing the
home persona (disconnected, disabled) makes the skill dormant — kept,
unlisted, not invocable — and it returns unchanged on reconnect;
deleting the persona or the owner deletes it (FK CASCADE).

HTTP-agnostic, like every service — raises ``backend.services.errors``
subclasses, never ``HTTPException``; ``backend/api/employee.py`` translates
at the REST boundary. Takes a bare ``user_id: UUID``, not an ``Actor`` —
these are user-scoped operations that write no admin audit row and never
branch on role (mirrors ``backend/services/conversations.py``'s own
reasoning).

**No admin-audit-table write.** ``audit_admin_actions`` is, by definition,
an ADMIN action log; creating/editing/deleting one's OWN personal skill is
not an admin action. Each mutating operation instead logs at INFO
(``logger.info``, structured — ``user_id``/``skill_id``/``persona_id``/tool
count), which is enough for an operator to trace "who taught what, when".

**Which tools a personal skill may declare.** Only
tools its home persona attaches (``persona_servers``; ``tool_names`` NULL
follows the server's current manifest) minus what the caller's security
profile denies — the "Tools it may use" checklist
(``list_teachable_servers``). Create and update refuse (422, naming only the
tool) a declared pair outside that set. The per-call twin is re-verified
fresh on every dispatch
(``backend.agents.groups.base.PersonaSubagent._check_dispatch_guards``,
``capability_revoked``), and the profile and the persona gate apply per
call as for every tool.

**Naming.** A personal skill's ``name``
(slug) is prefixed with an owner-derived, unguessable-in-practice token —
``f"p-{owner_user_id.hex[:8]}-{slug}"`` (still deduplicated through
``unique_slug``) — so it can never collide with an admin-chosen slug on
``backend.services.skills.create_skill``'s explicit-``name`` path (which
would otherwise 409 as "a skill named X already exists", an oracle
revealing a hidden personal skill's existence to an admin who can't see
it). This prefixed ``name`` is also the MODEL-FACING TOOL NAME registered for
the owner's own turns — a cosmetic detail only the owner ever sees.

**Screened on save.** A personal skill's name, description and
"Expects" hint are employee-written text that models later read (the routing line, the
consult listing, tool descriptions, the tool-less note), so create and
update run them through the caller's chat policy first
(``_screen_on_save``) — fail-closed, refused with the policy's own message.
"""

from __future__ import annotations

import logging
import uuid
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agents.chat_policy import PolicyGuardUnavailableError, screen_with_policy
from backend.agents.employee_text import unfence
from backend.agents.llm import _aggregate_usage, unattributed_model_calls
from backend.constants import PERSONAL_SKILL_SCREEN_UNAVAILABLE_DETAIL
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.personas import Persona
from backend.db.slug import slugify, unique_slug
from backend.mcp_client.mutating import infer_mutating_for_listing
from backend.rbac.enforce import attached_tools_for_persona, denied_tools, get_connected_personas
from backend.schemas.employee import EmployeeSkill
from backend.schemas.personal_skills import (
    PersonalSkillCreate,
    PersonalSkillToolIn,
    PersonalSkillUpdate,
    TeachableServer,
    TeachableTool,
)
from backend.services import automation_approval_sync as approval_sync
from backend.services._own_automation_steps import pause_automations_using_skill
from backend.services._session import session
from backend.services.employee_skill_view import skills_to_employee_skills
from backend.services.errors import (
    ConflictError,
    NotFoundError,
    ToolNotTeachableError,
    ValidationError,
)
from backend.services.skills import _reject_reserved_skill_name

logger = logging.getLogger(__name__)


async def _home_persona(db: AsyncSession, user_id: UUID, persona_id: UUID) -> Persona:
    """*persona_id*, which the caller must currently reach (connected and
    enabled). ``NotFoundError`` (404) otherwise — an unknown persona, one
    they are not connected to and a disabled one read the same."""
    for persona in await get_connected_personas(user_id, db):
        if persona.id == persona_id:
            return persona
    raise NotFoundError("Persona not found")


async def _teachable_pairs(
    db: AsyncSession, user_id: UUID, persona_id: UUID
) -> dict[UUID, set[str]]:
    """``{mcp_server_id: tool names}`` a personal skill taught on
    *persona_id* may declare: the persona's attached tools minus what *user_id*'s security
    profile denies. Empty unless the caller reaches the persona."""
    attached = await attached_tools_for_persona(user_id, persona_id, db)
    pairs = {(sid, tool) for sid, tools in attached.items() for tool in tools}
    denied = await denied_tools(user_id, pairs, db)
    out: dict[UUID, set[str]] = {}
    for sid, tool in pairs - denied:
        out.setdefault(sid, set()).add(tool)
    return out


def _validate_teachable(teachable: dict[UUID, set[str]], tools: list[PersonalSkillToolIn]) -> None:
    for position, t in enumerate(tools):
        if t.mcp_tool not in teachable.get(t.mcp_server_id, set()):
            raise ToolNotTeachableError(
                f"Tool {t.mcp_tool!r} is not attached to this persona — a personal skill "
                "can only use the tools the persona it is taught on attaches",
                position,
            )


def _screen_text(
    display_name: str | None, description: str | None, expects: str | None = None
) -> str:
    """What the save-time screen sends the guard: the employee-written
    fields a model will later read — the display name (it is the routing
    line's and a tool description's fallback when there is no description,
    and the skill's slug is derived from it), the description ("What it
    should do") and the "Expects" hint (the chat skill tools
    read it back into the model, through ``list_my_skills`` /
    ``read_my_skill``, so it is model-read text like the other two, and the
    Teach screen and the tools share this path). ``""`` when none is
    present.

    Each field is screened in its ``unfence``d form (B)
    — NFKC-normalised, invisible format characters dropped, fences removed
    — the exact form every prompt renders it in, so a term split by a
    zero-width character or spelled in full-width letters is screened as
    the model will read it. The raw text is what is stored."""
    name = unfence(display_name or "").strip()
    text = unfence(description or "").strip()
    hint = unfence(expects or "").strip()
    parts = []
    if name:
        parts.append(f"Skill name: {name}")
    if text:
        parts.append(f"What it should do: {text}")
    if hint:
        parts.append(f"What it expects: {hint}")
    return "\n".join(parts)


async def _screen_on_save(
    db: AsyncSession,
    user_id: UUID,
    skill_id: UUID,
    display_name: str | None,
    description: str | None,
    expects: str | None = None,
) -> None:
    """Screen a personal skill's text with *user_id*'s chat policy before
    it is saved — the same resolution, lists and guard model
    as a chat turn (``backend.agents.chat_policy.screen_with_policy``).

    No policy applies to the caller (workspace switch off, their profile
    exempts them, both lists blank) → not screened. Blocked →
    ``ValidationError`` (422) carrying the policy's refusal message.
    FAIL-CLOSED, unlike the per-turn screen: when the guard cannot run the
    save is refused with ``PERSONAL_SKILL_SCREEN_UNAVAILABLE_DETAIL`` (503)
    — nothing is lost by retrying a save. Stored skills are never
    re-screened when a policy is turned on later; the per-turn screen of a
    tool-less skill's note still covers them.

    **Token usage.** A save is not a turn — there is no
    ``audit_tool_calls`` row to carry the guard call's usage the way a
    chat turn's pre-flight does — so it is logged at INFO instead
    (``"Personal skill save screened by the chat policy"``: ``user_id``,
    ``skill_id`` — for a create, the id the new skill is saved under, or
    would have been had the save gone through — ``outcome``
    (``allowed | blocked | unavailable``) and the aggregated
    ``input_tokens``/``output_tokens``/``requests``). Nothing is logged when
    no policy applied (no guard call)."""
    text = _screen_text(display_name, description, expects)
    if not text:
        return
    usage: list[dict] = []
    outcome = "unavailable"
    try:
        # The one documented unattributed model call:
        # a save has no turn, so no trace to name the guard's model in.
        with unattributed_model_calls("personal-skill save-time guard screen"):
            block = await screen_with_policy(
                text,
                user_id=user_id,
                db=db,
                fail_open=False,
                fallback_model=None,
                audit_event_id=None,
                seq=None,
                usage_out=usage,
                actor="personal_skill_save",
            )
        outcome = "allowed" if block is None else "blocked"
    except PolicyGuardUnavailableError as exc:
        raise ValidationError(PERSONAL_SKILL_SCREEN_UNAVAILABLE_DETAIL, status_code=503) from exc
    finally:
        # Only when a guard call was actually attempted: an "allowed" with no
        # usage recorded means no policy applied (skipped at zero cost).
        if usage or outcome != "allowed":
            totals = _aggregate_usage(usage) or {}
            logger.info(
                "Personal skill save screened by the chat policy",
                extra={
                    "user_id": str(user_id),
                    "skill_id": str(skill_id),
                    "outcome": outcome,
                    "input_tokens": totals.get("input_tokens", 0),
                    "output_tokens": totals.get("output_tokens", 0),
                    "requests": totals.get("requests", 0),
                },
            )
    if block is not None:
        logger.info(
            "Personal skill save refused by the chat policy",
            extra={"user_id": str(user_id), "skill_id": str(skill_id), "reason": block.reason},
        )
        raise ValidationError(block.refusal_message, status_code=422)


async def _build_tool_rows(skill_id: UUID, tools: list[PersonalSkillToolIn]) -> list[SkillTool]:
    """Build (unflushed) ``SkillTool`` rows. ``mutating`` is ALWAYS left
    NULL — an employee cannot set an override (``PersonalSkillToolIn``
    carries no such field); classification is always resolved live —
    strictest across the granting declarations for a personal row (see
    ``backend.agents.groups.base._mutating_for_call`` /
    ``backend.services.employee_skill_view``)."""
    return [
        SkillTool(
            id=uuid.uuid4(),
            skill_id=skill_id,
            mcp_server_id=t.mcp_server_id,
            mcp_tool=t.mcp_tool,
            mutating=None,
        )
        for t in tools
    ]


async def _owned_skill(
    db: AsyncSession, user_id: UUID, skill_id: UUID, persona_id: UUID | None = None
) -> Skill:
    """Fetch *skill_id*, raising ``NotFoundError`` unless it exists AND is
    one of *user_id*'s personal skills — owner-only, 404 for anyone else
    including admins.

    *persona_id* (the chat skill tools): when given, the skill
    must also live on that home persona — one on another persona reads
    exactly like a skill that does not exist."""
    skill = await db.get(Skill, skill_id)
    if (
        skill is None
        or skill.owner_user_id != user_id
        or (persona_id is not None and skill.owner_persona_id != persona_id)
    ):
        raise NotFoundError("Skill not found")
    return skill


async def create_personal_skill(user_id: UUID, body: PersonalSkillCreate) -> EmployeeSkill:
    """Create a new personal skill for *user_id* on *body.persona_id* — the
    persona it is taught on becomes its home persona.

    Raises ``NotFoundError`` (404) if the caller does not currently reach
    that persona (unknown, not connected, or disabled). Raises
    ``ValidationError`` (422) when a declared tool is not one the persona
    attaches (and the caller's profile allows), or on a blank
    ``display_name``, or with the chat policy's refusal message when the
    policy blocks the name/description; ``ValidationError`` (503) when the
    policy's guard cannot run (``_screen_on_save``).
    """
    async with session() as db:
        home = await _home_persona(db, user_id, body.persona_id)

        trimmed_display_name = body.display_name.strip()
        if not trimmed_display_name:
            raise ValidationError("display_name must not be blank")

        # Owner-derived prefix — see the
        # module docstring's "Naming" note.
        prefixed_base = f"p-{user_id.hex[:8]}-{slugify(trimmed_display_name)}"
        slug = await unique_slug(db, Skill, prefixed_base)
        _reject_reserved_skill_name(slug)

        _validate_teachable(await _teachable_pairs(db, user_id, home.id), body.tools)

        # Last check before anything is written — the guard is
        # a model call, so the cheap refusals above go first.
        skill_id = uuid.uuid4()
        await _screen_on_save(
            db, user_id, skill_id, trimmed_display_name, body.description, body.expects
        )

        skill = Skill(
            id=skill_id,
            name=slug,
            display_name=trimmed_display_name,
            description=body.description,
            expects=body.expects,
            owner_user_id=user_id,
            owner_persona_id=home.id,
        )
        db.add(skill)

        tool_rows = await _build_tool_rows(skill.id, body.tools)
        for row in tool_rows:
            db.add(row)

        try:
            await db.commit()
        except IntegrityError as exc:
            # A same-named skill saved by another turn between the slug
            # check and this commit. No constraint detail leaves the service.
            await db.rollback()
            raise ConflictError(
                "A skill with that name was just saved at the same time; try again."
            ) from exc
        await db.refresh(skill)
        for row in tool_rows:
            await db.refresh(row)

        logger.info(
            "Personal skill created",
            extra={
                "user_id": str(user_id),
                "skill_id": str(skill.id),
                "persona_id": str(home.id),
                "tool_count": len(tool_rows),
            },
        )

        out = await skills_to_employee_skills(db, [skill], user_id)
        return out[0].model_copy(update={"persona_ids": [home.id]})


async def update_personal_skill(
    user_id: UUID,
    skill_id: UUID,
    patch: PersonalSkillUpdate,
    *,
    persona_id: UUID | None = None,
) -> EmployeeSkill:
    """Partially update the caller's OWN personal skill.

    Raises ``NotFoundError`` (404) if ``skill_id`` doesn't exist or isn't
    owned by *user_id*. Raises ``ValidationError`` (422) when ``tools`` is
    provided and one is not attached to the skill's home persona (or the
    caller's profile denies it), or with the chat policy's refusal message
    when it blocks a submitted name or description; ``ValidationError``
    (503) when the guard cannot run (``_screen_on_save``).
    *persona_id* narrows the skill to that home persona (``_owned_skill``)
    and requires the caller to reach it, as every chat skill tool does
    (``_home_persona``: dormant is not found).
    """
    async with session() as db:
        if persona_id is not None:
            await _home_persona(db, user_id, persona_id)
        skill = await _owned_skill(db, user_id, skill_id, persona_id)

        updates = patch.model_dump(exclude_unset=True, exclude={"tools"})
        if "display_name" in updates:
            trimmed = (updates["display_name"] or "").strip()
            if not trimmed:
                del updates["display_name"]
            else:
                updates["display_name"] = trimmed

        # The name/description this request submits are
        # screened (whether or not they changed — the UI always sends both);
        # a patch that touches neither is not.
        await _screen_on_save(
            db,
            user_id,
            skill_id,
            updates.get("display_name"),
            updates.get("description"),
            updates.get("expects"),
        )

        # What the skill says to do (its description and what it expects), as opposed to its name.
        instructions_changed = any(
            field in updates and updates[field] != getattr(skill, field)
            for field in ("description", "expects")
        )
        skill_changed = instructions_changed or (
            patch.tools is not None
            and {(t.mcp_server_id, t.mcp_tool) for t in patch.tools}
            != {
                (r.mcp_server_id, r.mcp_tool)
                for r in (await db.execute(select(SkillTool).where(SkillTool.skill_id == skill_id)))
                .scalars()
                .all()
            }
        )
        for field, value in updates.items():
            setattr(skill, field, value)

        tool_rows: list[SkillTool]
        if patch.tools is not None:
            _validate_teachable(
                await _teachable_pairs(db, user_id, skill.owner_persona_id), patch.tools
            )
            await db.execute(delete(SkillTool).where(SkillTool.skill_id == skill_id))
            tool_rows = await _build_tool_rows(skill_id, patch.tools)
            for row in tool_rows:
                db.add(row)

        cleared = await approval_sync.clear_for_skill_edit(db, skill_id) if skill_changed else []
        await db.commit()
        approval_sync.audit(cleared, reason=approval_sync.REASON_SKILL_EDITED)
        await db.refresh(skill)
        if patch.tools is not None:
            for row in tool_rows:
                await db.refresh(row)

        logger.info(
            "Personal skill updated",
            extra={"user_id": str(user_id), "skill_id": str(skill_id)},
        )

        out = await skills_to_employee_skills(db, [skill], user_id)
        return out[0].model_copy(update={"persona_ids": [skill.owner_persona_id]})


async def list_personal_skills_on_persona(user_id: UUID, persona_id: UUID) -> list[EmployeeSkill]:
    """The caller's OWN personal skills whose home persona is *persona_id*
    (the chat skill tools) — never a shared skill, another
    persona's skill or another user's. ``NotFoundError`` unless the caller
    currently reaches *persona_id*. Each row carries its resolved
    ``tools[]`` and ``automation_count``, as the Skills list does."""
    async with session() as db:
        await _home_persona(db, user_id, persona_id)
        skills = (
            (
                await db.execute(
                    select(Skill).where(
                        Skill.owner_user_id == user_id, Skill.owner_persona_id == persona_id
                    )
                )
            )
            .scalars()
            .all()
        )
        out = await skills_to_employee_skills(db, list(skills), user_id)
        return [s.model_copy(update={"persona_ids": [persona_id]}) for s in out]


async def get_personal_skill_on_persona(
    user_id: UUID, persona_id: UUID, skill_id: UUID
) -> EmployeeSkill:
    """One of the rows ``list_personal_skills_on_persona`` returns, or
    ``NotFoundError`` (the same sentence for a missing skill, another
    persona's, a shared one and another user's)."""
    async with session() as db:
        await _home_persona(db, user_id, persona_id)
        skill = await _owned_skill(db, user_id, skill_id, persona_id)
        out = await skills_to_employee_skills(db, [skill], user_id)
        return out[0].model_copy(update={"persona_ids": [persona_id]})


async def list_teachable_servers(user_id: UUID, persona_id: UUID) -> list[TeachableServer]:
    """The checklist data for "Tools it may use":
    the tools *persona_id* attaches (``persona_servers``; ``tool_names``
    NULL = the server's current manifest) minus what the caller's security
    profile denies — exactly the set ``create_personal_skill`` accepts. One
    row per attached server (the wire shape is ``TeachableServer``), each
    with its tools and their classification. A server with no teachable
    tool is left out.

    Raises ``NotFoundError`` (404) if the caller does not currently reach
    *persona_id* — the identical gate and error ``create_personal_skill``
    raises for the same persona.
    """
    async with session() as db:
        persona = await _home_persona(db, user_id, persona_id)
        teachable = await _teachable_pairs(db, user_id, persona.id)
        if not teachable:
            return []
        servers = {
            srv.id: srv
            for srv in (await db.execute(select(McpServer).where(McpServer.id.in_(set(teachable)))))
            .scalars()
            .all()
        }
        out: list[TeachableServer] = []
        for server_id, names in teachable.items():
            server = servers.get(server_id)
            if server is None:
                continue
            ordered = sorted(names)
            inferred = await infer_mutating_for_listing(db, server, ordered)
            out.append(
                TeachableServer(
                    mcp_server_id=server.id,
                    display_name=server.display_name,
                    tools=[
                        TeachableTool(
                            mcp_server_id=server.id,
                            mcp_tool=tool,
                            classification=(
                                "read_only" if inferred.get(tool) is False else "read_write"
                            ),
                        )
                        for tool in ordered
                    ],
                )
            )
        out.sort(key=lambda t: (t.display_name.lower(), t.mcp_server_id))
        return out


async def delete_personal_skill(
    user_id: UUID, skill_id: UUID, *, persona_id: UUID | None = None
) -> None:
    """Delete the caller's OWN personal skill.

    Raises ``NotFoundError`` (404) if ``skill_id`` doesn't exist or isn't
    owned by *user_id*.

    a step of one of the owner's own automations that
    runs this skill stays, marked broken (the database flips
    ``personal_skill_deleted`` as the skill row goes), and that automation is
    paused first — its instance to ``status='error'``, its trigger cursors
    cleared — until the owner replaces or removes the step. The deletion is
    never refused; ``EmployeeSkill.automation_count`` is the "Used by N of
    your automations" the delete confirmation warns with. *persona_id*
    narrows the skill to that home persona (``_owned_skill``).
    """
    async with session() as db:
        if persona_id is not None:
            await _home_persona(db, user_id, persona_id)
        skill = await _owned_skill(db, user_id, skill_id, persona_id)

        paused = await pause_automations_using_skill(db, user_id, skill_id)
        await db.delete(skill)
        await db.commit()

        logger.info(
            "Personal skill deleted",
            extra={
                "user_id": str(user_id),
                "skill_id": str(skill_id),
                "paused_automations": paused,
            },
        )
