"""Admin MCP Assistant agent.

Separate from the employee Supervisor. A native pydantic-ai TOOL-CALLING
agent over the Admin Control tool registry (``backend/admin_agent/tools/``)
— mirroring the PersonaSubagent tool loop (``backend/agents/groups/base.py``).

``AdminAgent.run`` registers EVERY tool in the registry (read-only AND
mutating) as pydantic-ai ``Tool``s (each a closure over ``actor``/an
``AdminToolAuditCtx``/a ``confirm_cb``, forwarding every call through
``run_admin_tool`` — THE safety chokepoint, never called directly) and
bounds the loop the same way it does: ``UsageLimits(tool_calls_limit=
ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN, request_limit=...)`` — its own fixed cap
(it is not a persona, so the per-persona limits never apply). A
mutating tool call is
gated by ``run_admin_tool``'s confirm-gate, fed by ``confirm_cb`` — see
``tools/wrapper.py``.

this used to be one of two behaviors, switched by
``system_config.admin_agent_tools_enabled`` (default OFF, running a
structured-output-only "draft and Save" path with no tools). That toggle
and the draft-and-Save path (``_run_without_tools``) are retired — the tool
loop is now the only behavior.
"""

import logging
from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel
from pydantic_ai import Agent, Tool
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.usage import UsageLimits

from backend.admin_agent.actions import AgentAction
from backend.admin_agent.tools import (
    AdminToolAuditCtx,
    ConfirmCallback,
    list_admin_tools,
    run_admin_tool,
)
from backend.admin_agent.tools.registry import PARKED_ADMIN_TOOLS, AdminTool
from backend.agents._history import HistoryFit
from backend.agents.backups import require_admin_agent_models

# Reused, NOT reimplemented — see backend/constants.py's "request_limit trap"
# note: the tool loop's request_limit must always be derived from
# ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN + headroom, never a second independent magic number.
from backend.agents.groups.base import _tool_loop_request_limit
from backend.agents.llm import Backup, run_agent_with_retry_fallback, watch_cut_off
from backend.constants import ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN, MARKDOWN_FORMAT_INSTRUCTION
from backend.providers.registry import resolve_model
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.conversation_summary import bind_answering_models

logger = logging.getLogger(__name__)


def offered_admin_tools() -> list[AdminTool]:
    """The registered tools the Assistant is offered: all but the parked ones."""
    return [t for t in list_admin_tools() if t.name not in PARKED_ADMIN_TOOLS]


class AdminAgentResponse(BaseModel):
    text: str
    actions: list[AgentAction] = []
    # The answer ended on the model's output limit after some text
    # (`finish_reason == 'length'`) — kept as it is; the panel shows the note.
    # The Admin Assistant has no Continue, and the flag is not stored with the
    # message (a reloaded history shows the text only).
    cut_off: bool = False
    # Why (`length` | `context_window`), set exactly when `cut_off` is.
    cut_off_reason: str | None = None


# This agent's system prompt — deliberately minimal and tool-focused, with NO
# full-platform context dump. The model learns what it can do from each
# registered tool's description (Tool.from_schema), and queries live data on
# demand rather than reading a static inventory — keeping the prompt small
# (which matters for weaker admin-agent models).
_TOOLS_SYSTEM_PROMPT = (
    "You are the Studio Assistant, an expert assistant for CollHive, an enterprise AI platform. "
    "Help the administrator by answering questions about how the platform is "
    "configured, and by making changes when asked.\n\n"
    "You have read-only Admin Control tools (each described in your tool list) that look "
    "up live platform data. When a question needs current data, call the appropriate "
    "tool, then answer using its result. Do NOT call the same tool again "
    "with the same arguments — you already have the data once it returns.\n\n"
    "You also have MUTATING tools that change platform configuration (e.g. creating, "
    "updating, or deleting an automation block). Every mutating tool call is blocked "
    "until the admin explicitly confirms it in the panel — you do NOT need to ask for "
    "confirmation yourself in text; the platform always asks. If a mutating call comes "
    "back declined, tell the admin plainly that the change was not applied and do not "
    "retry it automatically.\n\n"
    "You also have a `navigate` tool that opens a known admin panel page in the UI. "
    "Use it when the admin asks to open/show/go to a page (e.g. 'open the automation "
    "blocks page'). It only changes what's on screen — it does not read or change any "
    "data.\n\n"
    "Files: the admin can attach files to a message; they are listed after it as "
    "'<attachment:N> name (type, size)'. You never see a file's content: give the token to the "
    "tool parameter that takes a file (importing a definition, Try it). A file a tool produces "
    "(an export, a file a Try it sent) is offered to the admin as a download under your "
    "answer: say so and never paste its content.\n\n"
    "Secrets: when the admin gives you a secret value or a token to store, pass it only to "
    "the tool that stores it. Never repeat it in an answer and never write it into a service's "
    "code. Ask for it when it is needed; do not invent one.\n\n"
    "Services: a service is a tool function (or an existing MCP server) the admin defines. "
    "Saving its code writes an UNPUBLISHED version; employees call the published version until "
    "publish_service_version moves them. Check get_service_status after a save (extraction "
    "errors name the line), try it with try_service_tool, then publish. The tool descriptions "
    "hold the code format and the launch-spec format; follow them exactly.\n\n"
    + MARKDOWN_FORMAT_INSTRUCTION
)


class AdminAgent:
    """Runs one admin assistant turn. Instantiate per request."""

    async def run(
        self,
        *,
        prompt: str,
        audit_event_id: UUID | None = None,
        seq: list[int] | None = None,
        message_history: list[dict] | None = None,
        actor: Actor | None = None,
        confirm_cb: ConfirmCallback | None = None,
    ) -> AdminAgentResponse:
        """Execute one admin agent turn.

        Returns AdminAgentResponse with text and zero or more AgentActions.
        Raises ValueError if the Admin Assistant's model list is empty.

        Takes no ``db``: the only database work here — the
        ``system_config`` read and ``resolve_model``'s provider lookup — runs
        in a short-lived session this method opens itself (via the service
        seam) and closes BEFORE the tool loop starts, so no connection is
        pinned across the turn's LLM calls. The tools themselves call
        session-owning services and need no session from us.

        When ``message_history`` is provided (a list of ``{role, content}`` dicts),
        it is converted to PydanticAI ModelMessage objects and forwarded to
        ``run_agent_with_retry_fallback`` so the LLM sees the prior conversation turns.

        ``actor`` is the admin ``Actor`` executing this turn — required; the
        Admin Control tools call the service layer as this user.

        ``confirm_cb`` is forwarded, unexamined, straight through to every
        mutating tool's ``run_admin_tool`` call — see ``tools/wrapper.py``'s
        ``ConfirmCallback``. ``None`` (the default) is a fully valid value: a
        mutating tool call then falls back to the non-interactive
        ``confirm_required`` gate outcome (no execution, nothing silently
        approved).
        """
        async with session() as db:
            # One list — the first usable model runs the turn, the
            # rest are its backups.
            resolved = await require_admin_agent_models(db, resolve=resolve_model)

            if actor is None:
                raise ValueError("actor is required to run the AdminAgent")

            model, backups = resolved.model, resolved.backups
            # An empty "Conversation summary" list is written by the
            # Admin Assistant's own models.
            bind_answering_models(message_history, resolved)

        return await self._run_with_tools(
            model=model,
            backups=backups,
            prompt=prompt,
            actor=actor,
            audit_event_id=audit_event_id,
            seq=seq,
            message_history=message_history,
            confirm_cb=confirm_cb,
        )

    # ---------------------------------------------------------------------------
    # Native pydantic-ai tool loop over Admin Control tools
    # ---------------------------------------------------------------------------

    async def _run_with_tools(
        self,
        *,
        model: Any,
        backups: Sequence[Backup] = (),
        prompt: str,
        actor: Actor,
        audit_event_id: UUID | None,
        seq: list[int] | None,
        message_history: list[dict] | None,
        confirm_cb: ConfirmCallback | None = None,
    ) -> AdminAgentResponse:
        # Real callers (backend/api/admin/agent_ws.py) always mint a fresh
        # audit_event_id — the uuid4() fallback only exists so this method
        # can never crash a caller that omits it.
        audit_ctx = AdminToolAuditCtx(
            audit_event_id=audit_event_id if audit_event_id is not None else uuid4(),
            seq=seq if seq is not None else [0],
        )

        # Registers EVERY tool, mutating included — a mutating call is still
        # gated (run_admin_tool's confirm-gate, fed by confirm_cb here), never
        # skipped by being left unregistered. The one exception is a parked
        # tool (PARKED_ADMIN_TOOLS): a feature withheld for now, not a gate.
        tools = [
            self._build_pydantic_ai_tool(t, actor=actor, audit_ctx=audit_ctx, confirm_cb=confirm_cb)
            for t in offered_admin_tools()
        ]

        # A plain `str` output_type (the answer is Markdown text), NOT a
        # structured AdminAgentResponse. Forcing a complex structured output (the
        # AgentAction discriminated union) alongside a simple no-arg tool makes some
        # models loop on the tool
        # instead of emitting the harder structured output — which shows up as
        # repeated identical `list_automation_blocks` calls until the turn
        # cap. A string output lets the model just call the tool(s) and then
        # answer, and it aligns with the two-plane model: UI
        # effects come from *tool calls* (the view-plane tools), never from a
        # structured AgentAction output.
        agent: Agent[None, str] = Agent(
            model,
            output_type=str,
            instructions=_TOOLS_SYSTEM_PROMPT,
            tools=tools,
            retries=2,
        )
        # The history is fitted to the model being called, on every
        # attempt, with the rolling summary of what does not fit (kind
        # ``admin_assistant``); a plain list (a test) is fitted the same way.
        history_fit = HistoryFit(message_history or [], kind="admin_assistant")
        limits = UsageLimits(
            tool_calls_limit=ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN,
            request_limit=_tool_loop_request_limit(ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN),
        )
        try:
            with watch_cut_off() as cut_off_watch:
                result = await run_agent_with_retry_fallback(
                    agent,
                    prompt,
                    backups=backups,
                    # Never re-run the turn from its prompt — no retry, no backup
                    # hop — once a mutating admin tool has executed: a re-run
                    # could re-propose the same write behind a fresh Approve card
                    # (the principle). The
                    # model's failure then ends the turn like any other.
                    rerun_allowed=lambda: not audit_ctx.mutating_executed,
                    audit_event_id=audit_ctx.audit_event_id,
                    seq=audit_ctx.seq,
                    actor="admin_agent",
                    agent_purpose="admin_assistant",
                    history_fit=history_fit,
                    usage_limits=limits,
                )
        except UsageLimitExceeded:
            logger.warning(
                "Admin agent tool loop hit the %d-call cap for this turn",
                ADMIN_AGENT_MAX_TOOL_CALLS_PER_TURN,
            )
            return AdminAgentResponse(
                text=(
                    "I made several tool calls but reached this turn's limit before "
                    "finishing. Please ask again, more specifically, or as a follow-up."
                ),
                actions=[],
            )
        # Wrap the plain-text answer back into the AdminAgentResponse contract
        # the endpoint expects. AgentActions come ONLY from tool calls (the
        # "two-plane tool model") — never from the model's structured output
        # (output_type here is plain str) — so audit_ctx.actions (accumulated
        # by run_admin_tool's on_success_ui resolution across every call this
        # turn, in call order) IS the complete action list.
        return AdminAgentResponse(
            text=result.output,
            actions=audit_ctx.actions,
            cut_off=cut_off_watch.info is not None,
            cut_off_reason=cut_off_watch.info.reason if cut_off_watch.info is not None else None,
        )

    @staticmethod
    def _build_pydantic_ai_tool(
        tool: AdminTool,
        *,
        actor: Actor,
        audit_ctx: AdminToolAuditCtx,
        confirm_cb: ConfirmCallback | None = None,
    ) -> Tool:
        """Adapt one registered ``AdminTool`` into a pydantic-ai ``Tool``.

        Mirrors ``PersonaSubagent._build_skill_tool``: the closure
        captures ``actor``/``audit_ctx``/``confirm_cb`` and forwards
        every call through ``run_admin_tool`` — THE safety chokepoint
        (confirm-gate + audit) — never calling ``tool.handler`` directly. The
        resulting ``AdminToolResult`` (success, error, confirm_required, OR
        — declined) is always returned as a plain
        JSON-safe dict, never raised, so the model can read and react to the
        outcome. ``confirm_cb`` is passed through unconditionally — it is a
        no-op for a non-mutating tool (``run_admin_tool``'s gate only ever
        consults it when ``tool.mutating`` is true).
        """

        async def _call(**kwargs: Any) -> dict[str, Any]:
            result = await run_admin_tool(
                tool,
                kwargs,
                actor=actor,
                audit_ctx=audit_ctx,
                confirm_cb=confirm_cb,
            )
            return result.model_dump(mode="json")

        return Tool.from_schema(
            function=_call,
            name=tool.name,
            description=tool.description,
            json_schema=tool.input_model.model_json_schema(),
        )
