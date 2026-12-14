"""The chat automation tools (decisions 2026-11-23):
``list_my_automations``, ``read_my_automation``, ``create_my_automation``,
``update_my_automation``, ``delete_my_automation``.

They let a persona's run manage the caller's OWN automations on that
persona, through the same service functions and checks as the Automations screen
(``backend/services/automations.py``, ``automation_tool_approvals.py``): the same
starter shape ``POST /api/automations`` builds (trigger, action, delivery), no
graph editing - branches and extra steps stay in the composer.

**Scope, enforced from the run's own context, never from an argument.** The
persona is the one whose run makes the call, the user is that run's user. Only
the caller's own automations whose persona (``automations.persona_id``) is that
persona can be changed; another user's and another persona's read as the same "not
found". The caller's instances of admin templates that run as that persona are also LISTED
and READ, read-only, with the tools that still need the user's approval:
approving them is done on the automation's page, and the text the model reads says so. A
created automation belongs to that persona. The tools never add access: the blocks offered
are the screen's own catalogue for that persona, and a step can only call what the persona attaches.

**Webhooks and their one-time secrets.** A webhook trigger mints an inbound
secret and a webhook delivery an outbound signing secret, each shown exactly once. The tool
never holds one in a result: the handler stashes each as a ``SecretItem``
(``backend.services.message_secrets``: sealed onto the turn's prompt the moment it is made,
adopted by the reply that ends the turn, shown in a reveal box under it), and the model's
result says only that the secret is shown there, with the webhook's URL (not secret). A
schedule on a webhook-triggered automation stays refused, as the REST rules have it.

**Approvals.** Any AI step of the owner's own automation (a
free prompt, a shared skill or a personal skill) may call tools that WRITE or ask before
running; unattended, such a call is refused unless its owner approved the tool for that
step. ``approve_tools`` on create/update sets those approvals through the
same service (validated against what the step could call, audited as
``automation_step_tools_approved``), ADDING to what is already approved. A call that
carries a non-empty ``approve_tools`` ALWAYS
shows the ask card, whatever grant or admin setting says (``forces_ask`` below,
enforced in ``backend.agents.tool_confirm``). Every result lists the step's tools
that write or ask and are still not approved (``tools_needing_approval``, each with
``makes_changes``), so the answer can say so.

**Chat only.** ``create``/``update``/``delete`` refuse when the call is
made inside an automation run; an automation never creates or changes automations.
The read tools work in both.

**What is recorded.** ``audit_arguments`` / ``audit_result`` (hence the
streamed frames, the trace events and the audit step rows) hold ids, the name, the
schedule, block ids and approved tools; the prompt, and any other action parameter
value, only as a length. The model and the turn's later prompts still read the real
values.

**``commits_turn_first=True`` on all five**, as ``my_skills``: every call goes through
services that open their own session and commit (``create_automation``'s several
inserts, the approvals' delete+insert, ``delete_automation``'s savepoint), so the
turn's open transaction is committed first (the lesson). The reads need it too:
they lock nothing but would otherwise hold a second connection beside the turn's.
The secrets of a webhook create are made durable at once (``message_secrets.stash``, sealed
onto the turn's prompt) and adopted by whichever reply ends the turn.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError as PydanticValidationError

from backend.builtin_tools.base import BuiltinToolContext, BuiltinToolSpec
from backend.builtin_tools.errors import BuiltinToolError
from backend.constants import (
    BUILTIN_AUTOMATION_APPROVE_TOOLS_MAX,
    BUILTIN_AUTOMATION_LIST_MAX,
    BUILTIN_AUTOMATION_NAME_MAX_CHARS,
    BUILTIN_AUTOMATION_PROMPT_MAX_CHARS,
    BUILTIN_AUTOMATION_RECENT_RUNS,
    MESSAGE_SECRET_MAX_ITEMS,
)
from backend.db.constants import (
    PERSONAL_SKILL_BLOCK_ID,
    AutomationBlockKind,
    AutomationBlockSubtype,
    BuiltinTool,
)
from backend.environments.context import SecretItem, turn_session_owner
from backend.schemas.automations import (
    AutomationCreate,
    AutomationOut,
    AutomationSchedule,
    AutomationUpdate,
    StepToolApprovalsIn,
    StepToolRef,
)
from backend.services import message_secrets
from backend.services.errors import NotFoundError, ServiceError

logger = logging.getLogger(__name__)

_NOT_FOUND = (
    "No automation with that id among your own automations on this persona. "
    "Call list_my_automations to see them."
)
_PERSONA_UNAVAILABLE = (
    "Automations cannot be managed here: this persona is not available to the user right now."
)
_NO_PERSONA = "Automations cannot be managed here: this call was not made by a persona."
_CHAT_ONLY = (
    "Automations can only be created, changed or deleted in a chat with the user, never "
    "from inside an automation run."
)
_NO_SECRET_BOX = (
    "A webhook automation cannot be created here: its secret is shown to the user once, in a "
    "box under your answer, and this run has no such answer. Ask the user to use the "
    "Automations screen."
)
_BOX_FULL = (
    "This answer's reveal box is full: no more secrets can be shown in it. Nothing was "
    "created. Tell the user you will continue in a later message, or use the Automations "
    "screen."
)
_WEBHOOK_NOTE = (
    "A webhook block: the automation is started by an outside call instead of a schedule "
    "(send no schedule), or, for delivery, posts its result to 'delivery_target_url' (an "
    "https URL). Each mints a secret shown to the user once, in a box under your answer."
)
_SECRETS_NOTE = (
    "The secret(s) are shown to the user in a reveal box under your answer, for 24 hours or "
    "until dismissed; you never see them and cannot repeat them. Do not ask the user to paste "
    "one and never write one yourself. Tell the user to use Reveal and Copy in the box, and "
    "that a lost secret is replaced with Rotate on the Automations screen."
)
_NO_TOOLS_TO_APPROVE = (
    "approve_tools does not apply to this automation: its step has no tool that makes changes "
    "or asks before running, so there is nothing to approve."
)
_SCOPE_NOTE = (
    "Only the user's own automations on this persona are visible to this tool: "
    "never another person's, one on another persona, or a shared (admin) automation."
)
_READ_SCOPE_NOTE = (
    "Only the user's own automations on this persona are visible to this tool: "
    "never another person's or one on another persona. Admin templates the user enabled on "
    "this persona are listed too, read-only, under 'admin_templates' (their tools needing "
    "approval are approved by the user on the automation's page, not from chat)."
)
_TEMPLATE_NOTE = (
    "An admin template the user enabled: read-only here, and you cannot change, delete or "
    "approve tools for it. Tools that make changes need the user's own approval, given on "
    "the automation's page (Automations screen, open the automation, 'Tool approvals'); "
    "until then a run refuses them. Tell the user so if they ask for something it would write."
)
_APPROVE_NOTE = (
    "Optional: tools of the automation's step that make changes or ask before running, to "
    "approve for unattended runs (each item is the tool's server_id and tool name, from "
    "'tools_needing_approval' in an earlier result, or from the persona's tools). Without an "
    "approval a run refuses such a tool. Approving lets those tools run with nobody watching, "
    "so the user is always asked to confirm a call that carries this."
)

_AUTOMATION_ID_PROPERTY = {
    "type": "string",
    "description": "The automation's id, from list_my_automations.",
}
_SCHEDULE_PROPERTY = {
    "type": "object",
    "description": (
        "When it runs: either 'cron' (a 5-field cron expression such as '0 9 * * 1' for "
        "Mondays at 09:00, optionally with 'timezone', an IANA name such as 'America/New_York', "
        "default UTC) or 'interval_seconds' (every N seconds, at least 60). With 'cron' "
        "only, 'jitter_seconds' makes each run happen at a random time inside a window."
    ),
    "properties": {
        "cron": {"type": "string"},
        "timezone": {"type": "string"},
        "interval_seconds": {"type": "integer", "minimum": 60},
        "jitter_seconds": {
            "type": "integer",
            "minimum": 60,
            "maximum": 43200,
            "description": (
                "Optional, cron only: each run happens at a random time up to this many "
                "seconds after the cron time (e.g. cron `0 9 * * *` + 7200 = sometime between "
                "09:00 and 11:00). At most 43200, and smaller than the gap between the cron's "
                "runs."
            ),
        },
    },
    "additionalProperties": False,
}
_APPROVE_TOOLS_PROPERTY = {
    "type": "array",
    "maxItems": BUILTIN_AUTOMATION_APPROVE_TOOLS_MAX,
    "description": _APPROVE_NOTE,
    "items": {
        "type": "object",
        "properties": {
            "server_id": {"type": "string", "description": "The server's id."},
            "tool": {"type": "string", "description": "The tool's name on that server."},
        },
        "required": ["server_id", "tool"],
        "additionalProperties": False,
    },
}


def _automations():
    """The automations service, imported on first use: it reaches the tool
    resolver, which imports this package's registry."""
    from backend.services import automations

    return automations


def _approvals():
    from backend.services import automation_tool_approvals

    return automation_tool_approvals


def _persona(ctx: BuiltinToolContext) -> UUID:
    if ctx.persona_id is None:
        raise BuiltinToolError(_NO_PERSONA)
    return ctx.persona_id


def _chat_only(ctx: BuiltinToolContext) -> None:
    if ctx.in_automation:
        raise BuiltinToolError(_CHAT_ONLY)


def _uuid(arguments: dict[str, Any], key: str, *, hint: str, required: bool = True) -> UUID | None:
    value = arguments.get(key)
    if value is None:
        if required:
            raise BuiltinToolError(f"{key} is required: {hint}")
        return None
    if not isinstance(value, str):
        raise BuiltinToolError(f"{key} must be a string: {hint}")
    try:
        return UUID(value)
    except ValueError:
        raise BuiltinToolError(f"{key} is not a valid id: {hint}") from None


def _automation_id(arguments: dict[str, Any]) -> UUID:
    value = arguments.get("automation_id")
    if not isinstance(value, str):
        raise BuiltinToolError("automation_id must be a string: the id from list_my_automations.")
    try:
        return UUID(value)
    except ValueError:
        # An id that is not even a UUID is, to the model, simply not one of its automations.
        raise BuiltinToolError(_NOT_FOUND) from None


def _text(arguments: dict[str, Any], key: str, limit: int, *, required: bool = False) -> str | None:
    """A string argument, trimmed; ``None`` when absent. *required* refuses
    absent or blank."""
    if key not in arguments:
        if required:
            raise BuiltinToolError(f"{key} is required.")
        return None
    value = arguments[key]
    if not isinstance(value, str):
        raise BuiltinToolError(f"{key} must be a string.")
    value = value.strip()
    if required and not value:
        raise BuiltinToolError(f"{key} must not be blank.")
    if len(value) > limit:
        raise BuiltinToolError(f"{key} is too long ({len(value)} characters); use at most {limit}.")
    return value


def _schedule(arguments: dict[str, Any]) -> AutomationSchedule | None:
    if "schedule" not in arguments:
        return None
    raw = arguments["schedule"]
    if not isinstance(raw, dict):
        raise BuiltinToolError("schedule must be an object with 'cron' or 'interval_seconds'.")
    if "daily_at" in raw:
        raise BuiltinToolError("daily_at is not supported: use a 'cron' expression.")
    try:
        schedule = AutomationSchedule(**raw)
    except (PydanticValidationError, TypeError) as exc:
        reason = (
            "; ".join(str(e.get("msg", "")) for e in exc.errors())
            if isinstance(exc, PydanticValidationError)
            else "unknown field"
        )
        raise BuiltinToolError(f"schedule is not valid: {reason}") from None
    if schedule.cron is None and schedule.interval_seconds is None:
        raise BuiltinToolError("schedule must include either 'cron' or 'interval_seconds'.")
    return schedule


def _approve_tools(arguments: dict[str, Any]) -> list[StepToolRef]:
    raw = arguments.get("approve_tools")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise BuiltinToolError("approve_tools must be a list of {server_id, tool} items.")
    if len(raw) > BUILTIN_AUTOMATION_APPROVE_TOOLS_MAX:
        raise BuiltinToolError(
            f"too many tools in approve_tools; use at most {BUILTIN_AUTOMATION_APPROVE_TOOLS_MAX}."
        )
    out: list[StepToolRef] = []
    seen: set[tuple[UUID, str]] = set()
    for position, item in enumerate(raw, start=1):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("server_id"), str)
            or not isinstance(item.get("tool"), str)
        ):
            raise BuiltinToolError(
                f"approve_tools item #{position} must be an object with a server_id and "
                "a tool name."
            )
        try:
            server_id = UUID(item["server_id"])
        except ValueError:
            raise BuiltinToolError(
                f"approve_tools item #{position} has a server_id that is not a valid id."
            ) from None
        key = (server_id, item["tool"])
        if key in seen:
            raise BuiltinToolError(f"approve_tools item #{position} is listed more than once.")
        seen.add(key)
        out.append(StepToolRef(mcp_server_id=server_id, mcp_tool=item["tool"]))
    return out


def _refused(exc: ServiceError, *, persona_level: bool = False) -> BuiltinToolError:
    """A service refusal as the sentence the model reads. A missing automation is
    always the one uniform sentence; for the calls that name none (list, create)
    a missing persona gets its own."""
    if isinstance(exc, NotFoundError):
        return BuiltinToolError(_PERSONA_UNAVAILABLE if persona_level else _NOT_FOUND)
    return BuiltinToolError(str(exc))


# --- views ---------------------------------------------------------------------


def _schedule_view(out: AutomationOut) -> dict[str, Any] | None:
    trigger = next((s for s in out.steps if s.role == "trigger"), None)
    if trigger is None:
        return None
    params = trigger.params or {}
    interval = params.get("interval_seconds")
    if interval not in (None, ""):
        return {"interval_seconds": interval, "summary": f"every {interval} seconds"}
    cron = params.get("cron")
    if not isinstance(cron, str) or not cron.strip():
        return None
    view: dict[str, Any] = {"cron": cron, "timezone": params.get("timezone") or "UTC"}
    if params.get("jitter_seconds") is not None:
        view["jitter_seconds"] = params["jitter_seconds"]
    view["summary"] = trigger.schedule_summary or f"cron {cron}"
    return view


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _action_view(out: AutomationOut, *, with_text: bool) -> dict[str, Any] | None:
    step = next((s for s in out.steps if s.role == "action" and s.position == 0), None)
    if step is None:
        return None
    params = step.params or {}
    view: dict[str, Any] = {
        "step_id": str(step.id),
        "block_id": str(step.block_id),
        "kind": "personal_skill" if step.block_id == PERSONAL_SKILL_BLOCK_ID else "block",
    }
    if step.personal_skill_id is not None:
        view["personal_skill_id"] = str(step.personal_skill_id)
    if step.personal_skill_deleted:
        view["note"] = "This step's skill was deleted; the user must replace it on the screen."
    if with_text:
        view["params"] = params
    else:
        view["param_keys"] = sorted(params)
    return view


def _summary_view(out: AutomationOut) -> dict[str, Any]:
    return {
        "id": str(out.id),
        "name": out.display_name,
        "enabled": out.enabled,
        "status": out.status,
        "trigger": "webhook" if out.webhooks else "scheduled",
        "schedule": _schedule_view(out),
        "last_run_at": _iso(out.last_run_at),
        "last_error": out.last_error,
    }


def _detail_view(out: AutomationOut) -> dict[str, Any]:
    view = _summary_view(out)
    view["action"] = _action_view(out, with_text=True)
    if not out.persona_reachable:
        view["note"] = "This persona is not reachable for the user right now: runs are refused."
    return view


async def _own(ctx: BuiltinToolContext, automation_id: UUID) -> AutomationOut:
    """The caller's own automation on THIS persona, else the one uniform not-found:
    another user's, another persona's and an admin-blueprint instance are not
    visible. Scope is decided here, from the run's context."""
    persona_id = _persona(ctx)
    try:
        out = await _automations().get_automation(ctx.user_id, automation_id)
    except ServiceError as exc:
        raise _refused(exc) from exc
    if out.persona_id != persona_id:
        raise BuiltinToolError(_NOT_FOUND)
    return out


async def _runs(ctx: BuiltinToolContext, automation_id: UUID, limit: int) -> list[dict[str, Any]]:
    runs = await _automations().list_automation_runs(ctx.user_id, automation_id, limit=limit)
    return [
        {
            "id": str(r.id),
            "trigger": r.trigger,
            "started_at": _iso(r.started_at),
            "status": r.status,
            "error": r.error,
        }
        for r in runs
    ]


async def _asking(ctx: BuiltinToolContext, out: AutomationOut) -> list[dict[str, Any]]:
    """The automation's action-step tools that make changes or ask before running and are
    still not approved - what the answer must tell the user about."""
    step = next((s for s in out.steps if s.role == "action" and s.position == 0), None)
    if step is None:
        return []
    asks = await _approvals().step_tool_asks(ctx.user_id, out.id, step.id)
    return [
        {
            "server_id": str(t.mcp_server_id),
            "server": t.server,
            "tool": t.mcp_tool,
            "label": t.label,
            "makes_changes": t.writes,
        }
        for t in asks.tools
        if not t.approved
    ]


async def _template_asking(ctx: BuiltinToolContext, out: AutomationOut) -> list[dict[str, Any]]:
    """The tools of an enabled admin template that need the caller's approval and have none."""
    asks = await _approvals().unapproved_tools(ctx.user_id, out.id)
    return [
        {
            "server_id": str(t.mcp_server_id),
            "server": t.server,
            "tool": t.mcp_tool,
            "label": t.label,
            "makes_changes": t.writes,
        }
        for t in asks
    ]


async def _template_views(ctx: BuiltinToolContext, persona_id: UUID) -> list[dict[str, Any]]:
    from backend.services import automation_blueprints  # noqa: PLC0415 - lazy, like _automations

    views = []
    for out in await automation_blueprints.instances_on_persona(ctx.user_id, persona_id):
        view = _summary_view(out)
        view["kind"] = "admin_template"
        view["tools_needing_approval"] = await _template_asking(ctx, out)
        view["note"] = _TEMPLATE_NOTE
        views.append(view)
    return views


def _approval_note(needing: list[dict[str, Any]]) -> str:
    if not needing:
        return "No tool of this automation's step needs approval."
    return (
        "These tools make changes or ask before running, and the automation runs unattended: "
        "until they are approved (approve_tools, or on the Automations screen) a run that "
        "needs one refuses it and says so."
    )


# --- handlers ------------------------------------------------------------------


async def list_my_automations(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    persona_id = _persona(ctx)
    svc = _automations()
    try:
        everything = await svc.list_automations(ctx.user_id)
        mine = [a for a in everything if a.persona_id == persona_id][:BUILTIN_AUTOMATION_LIST_MAX]
        views = []
        for a in mine:
            # The list is lean (no steps): the detail read carries the schedule.
            detail = await svc.get_automation(ctx.user_id, a.id)
            view = _summary_view(detail)
            runs = await svc.list_automation_runs(ctx.user_id, a.id, limit=1)
            view["last_run"] = (
                {
                    "started_at": _iso(runs[0].started_at),
                    "status": runs[0].status,
                    "error": runs[0].error,
                }
                if runs
                else None
            )
            views.append(view)
        triggers = await svc.list_user_blocks(
            ctx.user_id, AutomationBlockKind.TRIGGER, persona_id=persona_id
        )
        actions = await svc.list_user_blocks(
            ctx.user_id, AutomationBlockKind.ACTION, persona_id=persona_id
        )
        deliveries = await svc.list_user_blocks(
            ctx.user_id, AutomationBlockKind.DELIVERY, persona_id=persona_id
        )
        skills = await svc.list_personal_skill_options_on_persona(ctx.user_id, persona_id)
    except ServiceError as exc:
        raise _refused(exc, persona_level=True) from exc

    def block(b: Any, *, with_schema: bool = False) -> dict[str, Any]:
        webhook = b.subtype == AutomationBlockSubtype.WEBHOOK
        view: dict[str, Any] = {
            "id": str(b.id),
            "name": b.display_name,
            "description": b.description,
            "available_in_chat": True,
        }
        if webhook:
            view["note"] = _WEBHOOK_NOTE
        if with_schema:
            view["parameter_schema"] = b.parameter_schema
        return view

    try:
        templates = await _template_views(ctx, persona_id)
    except ServiceError as exc:
        raise _refused(exc, persona_level=True) from exc
    return {
        "automations": views,
        "admin_templates": templates,
        "create_options": {
            "trigger_blocks": [block(b) for b in triggers],
            "action_blocks": [block(b, with_schema=True) for b in actions],
            "delivery_blocks": [block(b) for b in deliveries],
            "personal_skills": [
                {"id": str(s.skill_id), "name": s.display_name, "description": s.description}
                for s in skills
            ],
        },
    }


async def read_my_automation(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    wanted = _automation_id(arguments)
    try:
        out = await _own(ctx, wanted)
    except BuiltinToolError:
        # Not an own automation on this persona: perhaps an admin template the user enabled
        # (read-only).
        try:
            for view in await _template_views(ctx, _persona(ctx)):
                if view["id"] == str(wanted):
                    return {
                        "automation": view,
                        "tools_needing_approval": view["tools_needing_approval"],
                    }
        except ServiceError as exc:
            raise _refused(exc) from exc
        raise
    try:
        runs = await _runs(ctx, out.id, BUILTIN_AUTOMATION_RECENT_RUNS)
        needing = await _asking(ctx, out)
    except ServiceError as exc:
        raise _refused(exc) from exc
    return {
        "automation": _detail_view(out),
        "recent_runs": runs,
        "tools_needing_approval": needing,
    }


async def _pick_block(
    blocks: list[Any], block_id: UUID | None, *, label: str, key: str
) -> Any | None:
    """The chosen block: the named one (a webhook block too), or, when none is named, the
    only non-webhook one (the default is the schedule / the chat; a webhook is always asked
    for by id)."""
    if block_id is not None:
        chosen = next((b for b in blocks if b.id == block_id), None)
        if chosen is None:
            raise BuiltinToolError(
                f"{key} is not one of the available {label} blocks: copy an id from "
                "create_options in the list_my_automations result."
            )
        return chosen
    usable = [b for b in blocks if b.subtype != AutomationBlockSubtype.WEBHOOK]
    if len(usable) == 1:
        return usable[0]
    if not usable:
        raise BuiltinToolError(f"No {label} block is available here for this persona.")
    raise BuiltinToolError(
        f"{key} is required: several {label} blocks are available "
        "(see create_options in the list_my_automations result)."
    )


async def create_my_automation(
    ctx: BuiltinToolContext, arguments: dict[str, Any]
) -> dict[str, Any]:
    _chat_only(ctx)
    persona_id = _persona(ctx)
    name = _text(arguments, "name", BUILTIN_AUTOMATION_NAME_MAX_CHARS, required=True)
    assert name is not None
    schedule = _schedule(arguments)
    action_block_id = _uuid(
        arguments, "action_block_id", hint="from list_my_automations.", required=False
    )
    skill_id = _uuid(
        arguments, "personal_skill_id", hint="from list_my_automations.", required=False
    )
    if (action_block_id is None) == (skill_id is None):
        raise BuiltinToolError(
            "send exactly one of action_block_id (a block from create_options) or "
            "personal_skill_id (one of the user's own skills)."
        )
    prompt = _text(arguments, "prompt", BUILTIN_AUTOMATION_PROMPT_MAX_CHARS)
    params = arguments.get("action_params", {})
    if not isinstance(params, dict):
        raise BuiltinToolError("action_params must be an object.")
    params = dict(params)
    if prompt:
        params["prompt"] = prompt
    approvals = _approve_tools(arguments)
    if skill_id is not None and not params.get("prompt"):
        raise BuiltinToolError("prompt is required for a personal skill: what to ask it to do.")
    trigger_id = _uuid(
        arguments, "trigger_block_id", hint="from list_my_automations.", required=False
    )
    delivery_id = _uuid(
        arguments, "delivery_block_id", hint="from list_my_automations.", required=False
    )

    target_url = _text(arguments, "delivery_target_url", 2048)

    svc = _automations()
    try:
        trigger = await _pick_block(
            await svc.list_user_blocks(
                ctx.user_id, AutomationBlockKind.TRIGGER, persona_id=persona_id
            ),
            trigger_id,
            label="trigger",
            key="trigger_block_id",
        )
        delivery = await _pick_block(
            await svc.list_user_blocks(
                ctx.user_id, AutomationBlockKind.DELIVERY, persona_id=persona_id
            ),
            delivery_id,
            label="delivery",
            key="delivery_block_id",
        )
        webhook_trigger = trigger.subtype == AutomationBlockSubtype.WEBHOOK
        webhook_delivery = delivery.subtype == AutomationBlockSubtype.WEBHOOK
        if webhook_trigger and schedule is not None:
            raise BuiltinToolError(
                "A webhook trigger has no schedule: it runs when an outside call arrives. "
                "Leave 'schedule' out."
            )
        if not webhook_trigger and schedule is None:
            raise BuiltinToolError("schedule is required: when the automation should run.")
        if webhook_delivery and not target_url:
            raise BuiltinToolError(
                "delivery_target_url is required for a webhook delivery: the https URL the "
                "result is posted to."
            )
        conversation_id = _chat_conversation()
        if webhook_trigger or webhook_delivery:
            # Checked BEFORE anything is created: a secret with nowhere to go is lost.
            if conversation_id is None:
                raise BuiltinToolError(_NO_SECRET_BOX)
            held = await message_secrets.pending_count(conversation_id, ctx.user_id)
            if held + int(webhook_trigger) + int(webhook_delivery) > MESSAGE_SECRET_MAX_ITEMS:
                raise BuiltinToolError(_BOX_FULL)
        if action_block_id is not None:
            actions = await svc.list_user_blocks(
                ctx.user_id, AutomationBlockKind.ACTION, persona_id=persona_id
            )
            chosen = next((b for b in actions if b.id == action_block_id), None)
            if chosen is None:
                raise BuiltinToolError(
                    "action_block_id is not one of the available action blocks: copy an id "
                    "from create_options in the list_my_automations result."
                )
            required = (chosen.parameter_schema or {}).get("required", [])
            missing = [k for k in required if isinstance(k, str) and params.get(k) in (None, "")]
            if missing:
                raise BuiltinToolError(
                    "action_params is missing: " + ", ".join(sorted(missing)) + "."
                )
        out = await svc.create_automation(
            ctx.user_id,
            AutomationCreate(
                display_name=name,
                persona_id=persona_id,
                trigger_block_id=trigger.id,
                action_block_id=action_block_id or PERSONAL_SKILL_BLOCK_ID,
                action_params=params,
                schedule=schedule,
                delivery_block_id=delivery.id,
                delivery_target_url=target_url if webhook_delivery else None,
            ),
            personal_skill_id=skill_id,
        )
    except ServiceError as exc:
        raise _refused(exc, persona_level=True) from exc

    # The secrets exist from this moment: make them durable BEFORE anything else can fail
    # (approvals, the asking read), so no later error leaves an automation whose secrets
    # nobody saw.
    shown = await _hand_over_secrets(ctx, conversation_id, out)

    approved: list[dict[str, str]] = []
    if approvals:
        step = next(s for s in out.steps if s.role == "action" and s.position == 0)
        try:
            await _approvals().set_step_tool_approvals(
                ctx.user_id, out.id, step.id, StepToolApprovalsIn(tools=approvals)
            )
        except ServiceError as exc:
            # All or nothing: the automation was created by this very call, so it goes.
            try:
                await svc.delete_automation(ctx.user_id, out.id)
            except ServiceError:
                logger.warning(
                    "create_my_automation: cleanup of automation %s failed after its "
                    "approvals were refused",
                    out.id,
                    exc_info=True,
                )
                raise BuiltinToolError(
                    "The automation may have been created without its approvals: "
                    + _approval_refusal(exc)
                    + " Ask the user to check the Automations screen."
                ) from exc
            if shown and conversation_id is not None:
                # It is gone, and so are the secrets that belonged to it.
                await message_secrets.discard(conversation_id, ctx.user_id, [i.id for i in shown])
            raise BuiltinToolError("Nothing was created: " + _approval_refusal(exc)) from exc
        approved = [{"server_id": str(a.mcp_server_id), "tool": a.mcp_tool} for a in approvals]
    try:
        needing = await _asking(ctx, out)
    except ServiceError as exc:
        # The automation EXISTS (and its secrets are in the box): never a "not found".
        raise BuiltinToolError(
            f"The automation WAS created (id {out.id}, name {out.display_name!r}) but reading "
            "its tool approvals failed: do not create it again. Call read_my_automation with "
            "that id to check it." + (" " + _SECRETS_NOTE if shown else "")
        ) from exc
    result: dict[str, Any] = {
        "status": "created",
        "automation": _summary_view(out) | {"action": _action_view(out, with_text=False)},
        "approved_tools": approved,
        "tools_needing_approval": needing,
        "note": "The automation now appears on the user's Automations screen. "
        + _approval_note(needing),
    }
    if shown:
        result["secrets_shown"] = len(shown)
        # The URL is not secret (it alone cannot start the automation).
        result["webhook_urls"] = [w.url for w in out.webhooks or []]
        result["note"] += " " + _SECRETS_NOTE
    return result


def _chat_conversation() -> UUID | None:
    """The conversation of the chat turn this call runs in (where the reveal box goes), or
    ``None`` outside one."""
    owner = turn_session_owner.get()
    return owner.conversation_id if owner is not None else None


async def _hand_over_secrets(
    ctx: BuiltinToolContext, conversation_id: UUID | None, out: AutomationOut
) -> list[SecretItem]:
    """Make the secrets this create minted durable (``message_secrets.stash``: sealed onto
    the turn's prompt, adopted by whichever reply ends the turn) and return them. Nothing of
    a value is kept anywhere else: the result built from ``out`` never reads ``secret`` or
    ``delivery_webhook_secret``. If they cannot be stored the model is told the automation
    WAS created and the secrets were lost (Rotate is the way back)."""
    items: list[SecretItem] = []
    for w in out.webhooks or []:
        if w.secret:
            items.append(
                SecretItem(
                    id=uuid4(),
                    label=f"Webhook secret for {out.display_name}",
                    value=w.secret,
                    url=w.url,
                    auth_mode=w.auth_mode,
                    signature_header=w.signature_header,
                )
            )
    if out.delivery_webhook_secret:
        items.append(
            SecretItem(
                id=uuid4(),
                label=f"Delivery signing secret for {out.display_name}",
                value=out.delivery_webhook_secret,
                auth_mode=out.delivery_webhook_auth_type,
                signature_header=out.delivery_webhook_signature_header,
            )
        )
    if items:
        try:
            assert conversation_id is not None  # refused before the create when there is none
            await message_secrets.stash(conversation_id, ctx.user_id, items)
        except Exception as exc:
            logger.exception("create_my_automation: its secrets could not be stored")
            raise BuiltinToolError(
                f"The automation WAS created (id {out.id}, name {out.display_name!r}) but its "
                "secrets could not be stored, so the user will not see them. Do not create it "
                "again: tell the user to rotate its secret on the Automations screen."
            ) from exc
    return items


def _approval_refusal(exc: ServiceError) -> str:
    """The approvals' refusal, never echoing a model-supplied tool name."""
    return (
        "approve_tools has a tool that is not one of this step's tools that make changes or "
        "ask before running (see 'tools_needing_approval' in the read_my_automation result)."
        if not isinstance(exc, NotFoundError)
        else _NOT_FOUND
    )


async def _approve(
    ctx: BuiltinToolContext, out: AutomationOut, approvals: list[StepToolRef]
) -> list[dict[str, str]]:
    """ADD *approvals* to the step's approved set (validated service)."""
    step = next((s for s in out.steps if s.role == "action" and s.position == 0), None)
    if step is None:
        raise BuiltinToolError(_NO_TOOLS_TO_APPROVE)
    svc = _approvals()
    try:
        current = await svc.step_tool_asks(ctx.user_id, out.id, step.id)
        wanted = {(t.mcp_server_id, t.mcp_tool) for t in current.tools if t.approved}
        wanted |= {(a.mcp_server_id, a.mcp_tool) for a in approvals}
        await svc.set_step_tool_approvals(
            ctx.user_id,
            out.id,
            step.id,
            StepToolApprovalsIn(
                tools=[StepToolRef(mcp_server_id=s, mcp_tool=t) for s, t in sorted(wanted, key=str)]
            ),
        )
    except ServiceError as exc:
        raise BuiltinToolError(_approval_refusal(exc)) from exc
    return [{"server_id": str(a.mcp_server_id), "tool": a.mcp_tool} for a in approvals]


async def update_my_automation(
    ctx: BuiltinToolContext, arguments: dict[str, Any]
) -> dict[str, Any]:
    _chat_only(ctx)
    automation_id = _automation_id(arguments)
    enabled = arguments.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise BuiltinToolError("enabled must be true or false.")
    schedule = _schedule(arguments)
    approvals = _approve_tools(arguments)
    name = (
        _text(arguments, "name", BUILTIN_AUTOMATION_NAME_MAX_CHARS, required=True)
        if ("name" in arguments)
        else None
    )
    if enabled is None and schedule is None and not approvals and name is None:
        raise BuiltinToolError(
            "nothing to change: send at least one of name, enabled, schedule or approve_tools."
        )
    out = await _own(ctx, automation_id)
    if schedule is not None and out.webhooks:
        raise BuiltinToolError(
            "This automation is triggered by a webhook, so it has no schedule; change it on "
            "the Automations screen."
        )
    approved: list[dict[str, str]] = []
    if name is not None:
        # A taken name is refused before anything is approved or changed.
        try:
            await _automations().ensure_name_free(ctx.user_id, automation_id, name)
        except ServiceError as exc:
            raise _refused(exc) from exc
    if approvals:
        approved = await _approve(ctx, out, approvals)
    if enabled is not None or schedule is not None or name is not None:
        try:
            out = await _automations().update_automation(
                ctx.user_id,
                automation_id,
                AutomationUpdate(enabled=enabled, schedule=schedule, display_name=name),
            )
        except ServiceError as exc:
            raise _refused(exc) from exc
    try:
        needing = await _asking(ctx, out)
    except ServiceError as exc:
        raise _refused(exc) from exc
    return {
        "status": "updated",
        "automation": _summary_view(out) | {"action": _action_view(out, with_text=False)},
        "approved_tools": approved,
        "tools_needing_approval": needing,
        "note": _approval_note(needing),
    }


async def delete_my_automation(
    ctx: BuiltinToolContext, arguments: dict[str, Any]
) -> dict[str, Any]:
    _chat_only(ctx)
    automation_id = _automation_id(arguments)
    out = await _own(ctx, automation_id)
    svc = _automations()
    try:
        runs = await svc.count_automation_runs(ctx.user_id, automation_id)
        await svc.delete_automation(ctx.user_id, automation_id)
    except ServiceError as exc:
        raise _refused(exc) from exc
    return {
        "status": "deleted",
        "automation_id": str(automation_id),
        "name": out.display_name,
        "runs_deleted": runs,
        "note": (
            "The automation, its schedule and its run history "
            f"({runs} run{'' if runs == 1 else 's'}) are gone and cannot be restored."
        ),
    }


# --- what records may hold ---------------------------------------------------


def _chars(value: object) -> int:
    return len(value) if isinstance(value, str) else 0


def _forces_ask(arguments: dict[str, Any]) -> bool:
    """A call with a non-empty ``approve_tools`` always shows the ask card."""
    raw = arguments.get("approve_tools")
    return isinstance(raw, list) and len(raw) > 0


def audit_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """*arguments* without the prompt or any action parameter value: ids, the name,
    the schedule, block ids and the approved tools; the prompt as a length."""
    out: dict[str, Any] = {}
    for key in (
        "automation_id",
        "name",
        "enabled",
        "action_block_id",
        "personal_skill_id",
        "trigger_block_id",
        "delivery_block_id",
    ):
        if key in arguments:
            out[key] = arguments[key]
    schedule = arguments.get("schedule")
    if isinstance(schedule, dict):
        out["schedule"] = {
            k: schedule[k] for k in ("cron", "timezone", "interval_seconds") if k in schedule
        }
    if "prompt" in arguments:
        out["prompt_chars"] = _chars(arguments["prompt"])
    params = arguments.get("action_params")
    if isinstance(params, dict):
        out["action_param_keys"] = sorted(str(k) for k in params)
    approve = arguments.get("approve_tools")
    if isinstance(approve, list):
        out["approve_tools"] = [
            {"server_id": t.get("server_id"), "tool": t.get("tool")}
            for t in approve
            if isinstance(t, dict)
        ]
    return out


def _automation_record(view: object) -> dict[str, Any]:
    if not isinstance(view, dict):
        return {}
    action = view.get("action") if isinstance(view.get("action"), dict) else {}
    params = action.get("params")
    record = {k: view.get(k) for k in ("id", "name", "enabled", "status", "trigger", "schedule")}
    record["action_block_id"] = action.get("block_id")
    record["personal_skill_id"] = action.get("personal_skill_id")
    if isinstance(params, dict):
        record["action_param_keys"] = sorted(str(k) for k in params)
        record["prompt_chars"] = _chars(params.get("prompt"))
    elif isinstance(action.get("param_keys"), list):
        record["action_param_keys"] = action["param_keys"]
    return record


def audit_result(result: dict[str, Any]) -> dict[str, Any]:
    """*result* without prompt or parameter values and without any error text of
    a run: ids, names, schedules, block ids, approved tools and counts."""
    out: dict[str, Any] = {}
    for key in (
        "status",
        "automation_id",
        "name",
        "runs_deleted",
        "approved_tools",
        "secrets_shown",
    ):
        if key in result:
            out[key] = result[key]
    if isinstance(result.get("automation"), dict):
        out["automation"] = _automation_record(result["automation"])
    if isinstance(result.get("automations"), list):
        out["automations"] = [_automation_record(a) for a in result["automations"]]
    if isinstance(result.get("recent_runs"), list):
        out["recent_run_count"] = len(result["recent_runs"])
    if isinstance(result.get("tools_needing_approval"), list):
        out["tools_needing_approval"] = [
            {"server_id": t.get("server_id"), "tool": t.get("tool")}
            for t in result["tools_needing_approval"]
            if isinstance(t, dict)
        ]
    options = result.get("create_options")
    if isinstance(options, dict):
        out["create_options"] = {
            k: len(v) if isinstance(v, list) else 0 for k, v in options.items()
        }
    return out


LIST_MY_AUTOMATIONS_SPEC = BuiltinToolSpec(
    name=BuiltinTool.LIST_MY_AUTOMATIONS,
    description=(
        "List the user's own automations on this persona, each with its id, name, "
        "enabled/status, schedule and last run. Also returns 'create_options': the trigger, "
        "action and delivery blocks and the user's personal skills this persona can build an "
        "automation from (a webhook block starts it from an outside call and mints a secret "
        "that is shown to the user in a reveal box under your answer): use it when "
        "creating one. " + _READ_SCOPE_NOTE
    ),
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    read_only=True,
    handler=list_my_automations,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
)

READ_MY_AUTOMATION_SPEC = BuiltinToolSpec(
    name=BuiltinTool.READ_MY_AUTOMATION,
    description=(
        "Read one of the user's automations on this persona: its schedule, what its action "
        "step does, its recent runs and the tools of its step that make changes or ask before "
        "running and are not yet approved. " + _READ_SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {"automation_id": _AUTOMATION_ID_PROPERTY},
        "required": ["automation_id"],
        "additionalProperties": False,
    },
    read_only=True,
    handler=read_my_automation,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
)

CREATE_MY_AUTOMATION_SPEC = BuiltinToolSpec(
    name=BuiltinTool.CREATE_MY_AUTOMATION,
    description=(
        "Set up a new automation for the user on this persona: it runs on a schedule (or, with "
        "a webhook trigger, when an outside call arrives), does one action and delivers the "
        "result to a chat (or, with a webhook delivery, posts it to a URL). Pick the action from "
        "create_options in list_my_automations: either 'action_block_id' (a shared block) or "
        "'personal_skill_id' (one of the user's own skills, with a 'prompt' saying what to ask "
        "it). A webhook trigger or delivery (named by its block id, with a 'delivery_target_url' "
        "for a delivery; no schedule for a webhook trigger) mints a secret that is shown to "
        "the user once in a reveal box under your answer: you never see it, so tell the user to "
        "Reveal and Copy it. The result lists the step's tools that make changes or ask before "
        "running and are not yet approved: tell the user, because an unattended run stops at them. "
        "Create an automation only when the user asked for one. " + _SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "maxLength": BUILTIN_AUTOMATION_NAME_MAX_CHARS,
                "description": "A short name for the automation.",
            },
            "schedule": _SCHEDULE_PROPERTY,
            "action_block_id": {
                "type": "string",
                "description": "A shared action block (create_options); or personal_skill_id.",
            },
            "personal_skill_id": {
                "type": "string",
                "description": "One of the user's skills (create_options); or action_block_id.",
            },
            "prompt": {
                "type": "string",
                "maxLength": BUILTIN_AUTOMATION_PROMPT_MAX_CHARS,
                "description": "What the step should do each run (required for a personal skill).",
            },
            "action_params": {
                "type": "object",
                "description": "Parameters for a shared action block, per its parameter_schema.",
            },
            "trigger_block_id": {
                "type": "string",
                "description": (
                    "Optional: the trigger block (a webhook one only by its id), when several "
                    "are available."
                ),
            },
            "delivery_block_id": {
                "type": "string",
                "description": "Optional: a delivery block, when several are available.",
            },
            "delivery_target_url": {
                "type": "string",
                "description": "For a webhook delivery only: the https URL to post the result to.",
            },
            "approve_tools": _APPROVE_TOOLS_PROPERTY,
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    read_only=False,
    handler=create_my_automation,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
    forces_ask=_forces_ask,
)

UPDATE_MY_AUTOMATION_SPEC = BuiltinToolSpec(
    name=BuiltinTool.UPDATE_MY_AUTOMATION,
    description=(
        "Change one of the user's automations on this persona. Send only what changes: "
        "'name' (renames it; the user's other automations must not already have that name, "
        "ignoring case), 'enabled' (true resumes it, false pauses it), 'schedule' and/or "
        "'approve_tools' (adds to the tools already approved for the step). The result lists the "
        "step's tools that make changes or ask before running and are still not approved. Change "
        "an automation only when the user asked for it. " + _SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {
            "automation_id": _AUTOMATION_ID_PROPERTY,
            "name": {
                "type": "string",
                "description": "A new name, unique among the user's automations.",
            },
            "enabled": {"type": "boolean"},
            "schedule": _SCHEDULE_PROPERTY,
            "approve_tools": _APPROVE_TOOLS_PROPERTY,
        },
        "required": ["automation_id"],
        "additionalProperties": False,
    },
    read_only=False,
    handler=update_my_automation,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
    forces_ask=_forces_ask,
)

DELETE_MY_AUTOMATION_SPEC = BuiltinToolSpec(
    name=BuiltinTool.DELETE_MY_AUTOMATION,
    description=(
        "Delete one of the user's automations on this persona. This destroys the automation, "
        "its schedule and its whole run history, and cannot be undone; the result reports how "
        "many runs went. Delete an automation only when the user asked for it. " + _SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {"automation_id": _AUTOMATION_ID_PROPERTY},
        "required": ["automation_id"],
        "additionalProperties": False,
    },
    read_only=False,
    destructive=True,
    handler=delete_my_automation,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
)
