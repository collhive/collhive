"""Admin Control tool registry.

Engine-agnostic on purpose: a tool here is a plain Python callable plus
declarative metadata (``name``, ``mutating``, ``on_success_ui``) — no
pydantic-ai import anywhere in this package. The admin tool loop adapts these into
pydantic-ai ``Tool``s (``Tool.from_schema``, mirroring the PersonaSubagent tool loop) for the
AdminAgent's tool loop; this module has to work standalone,
directly callable, and unit-testable with no LLM involved at all.

Mirrors the skill model: each admin tool has a typed Pydantic input and a
handler that calls into the shared service layer
(``backend/services/...``) — it never reimplements admin logic itself.
``mutating`` is the confirm-gate flag consumed by ``wrapper.run_admin_tool``.
Since these are first-party tools we author ourselves (not admin-declared
external MCP tools), we self-classify ``mutating`` here instead of depending on MCP server
annotations.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from backend.constants import LOCAL_MCP_SERVERS_PARKED
from backend.services.confirm_details import ConfirmDetails

# Referenced only in the ``AdminTool.handler`` docstring below (the expected
# handler signature) — not imported, to avoid an unused-import lint failure.
# See ``wrapper.py`` for the real ``db``/``actor`` typing at the call site.


@dataclass(frozen=True)
class Ref:
    """A tiny typed path-pick into a tool handler's return value.

    NOT a string DSL (design note) — just a dotted
    attribute/key path resolved against the handler's ``result`` at
    ``on_success_ui`` resolution time (``wrapper.py``'s ``_resolve_ui_effect``).
    ``Ref("result.id")`` looks up ``result["id"]`` (dict) or ``result.id``
    (attribute) off whatever ``AdminTool.handler`` returned. The leading
    ``"result"`` segment is a label, not a lookup step — it documents that the
    path is rooted at the handler's return value (the only source
    supported; a future ``args``-rooted ``Ref`` would extend, not replace,
    this).
    """

    path: str
    # Optional route template filled with the picked value, for a destination
    # that carries the record id (``"/admin/tools/environments/{}"``). A pick that misses still
    # resolves to nothing, never to a template
    # with a hole in it.
    template: str | None = None


@dataclass(frozen=True)
class UiEffect:
    """Declarative post-success UI-effect descriptor.

    Per the design note ("UI effects: server tools + client
    actions, declaratively bound", 2026-08-02): this binds a tool to the
    view-plane effect(s) it should produce on success. Consumed by
    ``wrapper.run_admin_tool`` via ``_resolve_ui_effect``, which
    translates it into a concrete ``AgentAction`` on the existing
    ``AdminAgentResponse.actions`` wire channel — ``navigate`` -> ``NavigateTo``,
    ``focus`` -> ``FocusElement``. Each field accepts either a literal string
    (used as-is) or a ``Ref`` (resolved against the handler's result).

    ``refresh`` is carried but NOT yet resolved into an action — there is no
    corresponding ``AgentAction`` wire type yet (a ``Resource`` enum + action
    is future work); setting it today is a no-op.
    """

    navigate: str | Ref | None = None
    refresh: str | None = None
    focus: str | Ref | None = None


AdminToolHandler = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class AdminTool:
    """One registered Admin Control tool: metadata + handler.

    ``handler`` must be an ``async def handler(args: input_model, *,
    actor: Actor) -> Any`` — called only through
    ``wrapper.run_admin_tool``, never directly, so the confirm-gate + audit
    chokepoint can't be bypassed.

    ``description`` is the natural-language description
    handed to the LLM when this tool is adapted into a pydantic-ai ``Tool``
    (``backend/admin_agent/agent.py``) — engine-agnostic like everything else
    here (a plain string field), so this module still has no pydantic-ai
    import. ``None`` is valid (``Tool.from_schema`` accepts ``description:
    str | None``); every built-in tool sets one in practice.
    """

    name: str
    mutating: bool
    handler: AdminToolHandler
    input_model: type[BaseModel]
    on_success_ui: UiEffect | None = None
    description: str | None = None
    # Optional read-only ``async (args: input_model, *, actor) -> ConfirmDetails
    # | None``: what the confirm card should show (generic - any mutating tool
    # may supply one).
    confirm_details: Callable[..., Awaitable[ConfirmDetails | None]] | None = None
    # Argument fields whose VALUE the trace must not keep (code, a service call's
    # arguments): recorded as ``{sha256, size}``. ``redact_card``: the confirm card's
    # rows and notes (a code diff, the arguments) are kept as labels only.
    redact_args: tuple[str, ...] = ()
    redact_card: bool = False
    # Argument fields that hold a SECRET VALUE the admin typed into the chat (a service secret,
    # a definition source's token, an OAuth client secret). Their value is kept
    # out of the trace (``{redacted, length}``), the confirm frame and the card, and is scrubbed
    # from the turn's debug payloads, the stored answer and the stored prompt once the turn is
    # over (``wrapper.turn_secret_values``). The model necessarily sees it: it wrote the call.
    secret_args: tuple[str, ...] = ()


_REGISTRY: dict[str, AdminTool] = {}


def admin_tool(
    *,
    name: str,
    mutating: bool,
    input_model: type[BaseModel],
    on_success_ui: UiEffect | None = None,
    description: str | None = None,
    confirm_details: Callable[..., Awaitable[ConfirmDetails | None]] | None = None,
    redact_args: tuple[str, ...] = (),
    redact_card: bool = False,
    secret_args: tuple[str, ...] = (),
) -> Callable[[AdminToolHandler], AdminToolHandler]:
    """Register a handler as an Admin Control tool.

    Raises ``ValueError`` on a duplicate ``name`` — the registry is a process
    global keyed by name, so a collision is almost certainly a copy-paste bug,
    never a valid override.
    """

    def decorator(fn: AdminToolHandler) -> AdminToolHandler:
        if name in _REGISTRY:
            raise ValueError(f"Admin tool {name!r} is already registered")
        _REGISTRY[name] = AdminTool(
            name=name,
            mutating=mutating,
            handler=fn,
            input_model=input_model,
            on_success_ui=on_success_ui,
            description=description,
            confirm_details=confirm_details,
            redact_args=redact_args,
            redact_card=redact_card,
            secret_args=secret_args,
        )
        return fn

    return decorator


def get_admin_tool(name: str) -> AdminTool | None:
    """Look up a registered tool by name, or None if unregistered."""
    return _REGISTRY.get(name)


# Registered tools the Admin Assistant is not offered for now. They stay
# registered (and tested), so bringing one back is a constant, not new code.
PARKED_ADMIN_TOOLS: frozenset[str] = (
    frozenset({"create_local_mcp_server"}) if LOCAL_MCP_SERVERS_PARKED else frozenset()
)


def list_admin_tools() -> list[AdminTool]:
    """Return every registered Admin Control tool.

    The admin tool loop enumerates these to register them as pydantic-ai ``Tool``s on the
    AdminAgent.
    """
    return list(_REGISTRY.values())
