"""Shared helper for resolving tool metadata from an MCP server.

Handles ``native_mcp`` (reads ``capability_manifest``), ``wrapper``
(synthesises from ``api_wrappers.operations``), ``local`` (reads the
declared manifest), ``environment`` (synthesises from its declared tools
and the built-ins) and ``builtin`` (synthesised from the in-code
registry) server kinds.  Returns a
dict keyed by tool name so callers can look up metadata in O(1).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, TypedDict

from backend.api_wrappers.operations import operations_to_capability_manifest
from backend.builtin_tools.registry import builtin_manifest
from backend.db.constants import McpServerKind
from backend.environments.manifest import SECRET_INPUTS_KEY, environment_manifest
from backend.environments.service_manifest import service_manifest
from backend.mcp_client.manifest import manifest_tools
from backend.services import _tool_resolver

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import McpServer

logger = logging.getLogger(__name__)


class ToolMeta(TypedDict, total=False):
    description: str | None
    input_schema: dict | None
    #: The inputs the tool takes as secrets (an environment's or a code service's tool that
    #: declares some); absent for every other tool.
    secret_inputs: list[str]


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _dict_or_none(value: object) -> dict | None:
    return value if isinstance(value, dict) and value else None


async def resolve_server_manifest(
    db: AsyncSession,
    server: McpServer,
) -> object:
    """Return *server*'s ``tools/list``-shaped manifest as stored, or ``None`` when it has none.

    As stored means not re-validated: ``fetch_manifest`` validates what it
    returns, but a row stored before that, or a local
    server's declared manifest, can be any JSON. Read its tools through
    ``backend.mcp_client.manifest.manifest_tools``.

    ``native_mcp``: the cached ``capability_manifest`` (``None`` until the
    first fetch). ``wrapper``: synthesised from ``api_wrappers.operations``
    (``operations_to_capability_manifest`` — name, description and an input
    schema per enabled operation; never the wrapper's ``base_config`` or
    ``token_injection``). ``local``: the admin-declared ``declared_manifest``.
    ``builtin``: synthesised from the ``BuiltinTool`` registry
    (``builtin_manifest``). ``service``: synthesised from the tools
    of its active revision (``service_manifest``). ``environment``: synthesised from
    ``execution_environments`` and its ``environment_tools``
    (``environment_manifest`` — the built-ins
    ``session_start``/``session_end``/``read_file``/``write_file``/
    ``import_attachment``, ``exec`` when enabled, and the declared tools); never
    cached on the server row.
    The one place that knows where each kind keeps its manifest — both
    ``resolve_server_tools`` below and the admin manifest view
    read it through here. May raise; ``resolve_server_tools`` is the
    never-raising form.
    """
    if server.kind == McpServerKind.NATIVE_MCP:
        return server.capability_manifest

    if server.kind == McpServerKind.WRAPPER:
        wrapper = await _tool_resolver.get_wrapper_for_server(db, server.id)
        if wrapper is None:
            return None
        return operations_to_capability_manifest(wrapper.operations or [])

    if server.kind == McpServerKind.LOCAL:
        local = await _tool_resolver.get_local_server(db, server.id)
        if local is None:
            return None
        return local.declared_manifest

    if server.kind == McpServerKind.ENVIRONMENT:
        definition = await _tool_resolver.get_environment_definition(db, server.id)
        if definition is None:
            return None
        environment, tools = definition
        return environment_manifest(
            display_name=server.display_name,
            exec_tool_enabled=environment.exec_tool_enabled,
            tools=tools,
            settings=environment.settings,
        )

    if server.kind == McpServerKind.BUILTIN:
        # Synthesised from the in-code registry, never stored.
        return builtin_manifest()

    if server.kind == McpServerKind.SERVICE:
        # The tools of the service's active revision (none while it
        # has none, or when its sidecar is missing).
        return service_manifest(await _tool_resolver.get_service_published_tools(db, server.id))

    return None


def _secret_meta(server: McpServer, entry: dict) -> dict[str, list[str]]:
    """The inputs a tool declares as secrets: honoured for an environment or a code service only
    (their manifest is written by CollHive); a native MCP server's own wire manifest never is."""
    if server.kind not in (McpServerKind.ENVIRONMENT, McpServerKind.SERVICE):
        return {}
    raw = entry.get(SECRET_INPUTS_KEY)
    names = [n for n in raw if isinstance(n, str)] if isinstance(raw, list) else []
    return {"secret_inputs": names} if names else {}


async def resolve_server_tools(
    db: AsyncSession,
    server: McpServer,
) -> dict[str, ToolMeta]:
    """Return ``{tool_name: ToolMeta}`` for *server*.

    Gracefully handles servers with no manifest / wrapper (returns ``{}``).
    Never raises — logs warnings on unexpected errors.
    """
    try:
        manifest = await resolve_server_manifest(db, server)
        return {
            t["name"]: ToolMeta(
                description=_str_or_none(t.get("description")),
                input_schema=_dict_or_none(t.get("inputSchema")),
                **_secret_meta(server, t),
            )
            for t in manifest_tools(manifest)
        }
    except Exception:
        logger.warning(
            "resolve_server_tools failed for server %r (%s) — returning empty",
            getattr(server, "name", server.id),
            server.kind,
            exc_info=True,
        )

    return {}
