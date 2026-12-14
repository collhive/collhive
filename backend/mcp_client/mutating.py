"""Inference helper: determine whether a skill's bound tool is mutating.

Design (extended):
  - ``false``  — read-only
                 (HTTP GET / HEAD / OPTIONS, or MCP ``readOnlyHint: true``)
  - ``true``   — mutating
                 (HTTP POST / PUT / PATCH / DELETE, or MCP ``readOnlyHint: false``,
                 or — as a fallback when ``readOnlyHint`` is absent —
                 ``destructiveHint: true``)
  - ``null``   — unclassified (method/annotations unknown)

For ``native_mcp`` / ``local`` / ``environment`` servers, classification reads the MCP spec's
tool **annotations** (``readOnlyHint`` / ``destructiveHint``) off the tool
entry in the server's manifest — an authoritative, spec-sanctioned statement
from the tool author, never a name-based guess. "Mapping
tightened" for the canonical mapping: ``readOnlyHint`` is the primary signal
(CollHive's flag is binary — read-only vs not — so every write, additive or
destructive, is ``mutating=true``); ``destructiveHint: true`` is only a
fallback that can *promote* an otherwise-unclassified tool to ``true``, never
a way to *downgrade* one to read-only.

This module ONLY stores and infers the flag.  Enforcement happens elsewhere, at the per-call
chokepoint.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from backend.constants import MUTATING_HTTP_METHODS, READ_ONLY_HTTP_METHODS
from backend.db.constants import McpServerKind
from backend.mcp_client.manifest import manifest_tools
from backend.mcp_client.tool_resolver import resolve_server_manifest
from backend.services import _mutating

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import McpServer

logger = logging.getLogger(__name__)


def _mutating_from_annotations(tool: dict) -> bool | None:
    """Apply the canonical MCP-annotation mapping to a single tool dict.

    ``tool`` is one entry from a ``tools/list``-shaped manifest, i.e.
    ``{"name": ..., "description": ..., "inputSchema": ..., "annotations": {...}}``.

    Mapping (canonical — "Mapping tightened" comment):
      * ``annotations.readOnlyHint is True``  → ``False`` (read-only)
      * ``annotations.readOnlyHint is False`` → ``True``  (mutating)
      * ``readOnlyHint`` absent AND ``annotations.destructiveHint is True`` → ``True``
      * neither present (or no ``annotations`` at all) → ``None``
    """
    annotations = tool.get("annotations")
    if not isinstance(annotations, dict):
        return None

    read_only_hint = annotations.get("readOnlyHint")
    if read_only_hint is True:
        return False
    if read_only_hint is False:
        return True

    if annotations.get("destructiveHint") is True:
        return True

    return None


def _find_tool(manifest: dict | None, mcp_tool: str) -> dict | None:
    return next((t for t in manifest_tools(manifest) if t["name"] == mcp_tool), None)


async def infer_mutating(
    db: AsyncSession,
    mcp_server_id: object,
    mcp_tool: str,
) -> bool | None:
    """Return ``False`` (read-only), ``True`` (mutating), or ``None`` (unknown).

    Rule (v1 + extension):
      * Server is a **wrapper** with **HTTP transport**: look up the operation
        whose ``name`` equals *mcp_tool* in ``api_wrappers.operations`` JSONB.
        Read its ``method`` field:
          - GET / HEAD / OPTIONS → ``False``
          - POST / PUT / PATCH / DELETE → ``True``
          - anything else or field absent → ``None``
      * CLI wrapper (``transport == 'cli_subprocess'``) → ``None``.
      * Server is **native_mcp**: look up *mcp_tool* in
        ``mcp_servers.capability_manifest["tools"]`` and apply the MCP
        annotation mapping (see ``_mutating_from_annotations``).
      * Server is **local**: look up *mcp_tool* in the sibling
        ``local_mcp_servers.declared_manifest["tools"]`` and apply the same
        mapping.
      * Server is an **environment** or **builtin**:
        look up *mcp_tool* in its synthesised manifest
        (``resolve_server_manifest``) — every entry, built-in or declared,
        carries both hints — and apply the same mapping.

    Never raises — logs a warning and returns ``None`` on unexpected errors so
    a missing inference never blocks skill creation.
    """
    try:
        server: McpServer | None = await _mutating.get_mcp_server(db, mcp_server_id)
        if server is None:
            return None

        if server.kind == McpServerKind.WRAPPER:
            wrapper = await _mutating.get_wrapper_for_server(db, mcp_server_id)
            if wrapper is None:
                return None

            # Only HTTP transport supports deterministic method-based classification.
            if wrapper.transport != "http":
                return None

            ops: list[dict] = wrapper.operations or []
            op = next((o for o in ops if o.get("name") == mcp_tool), None)
            if op is None:
                return None

            method: str = (op.get("method") or "").upper()
            if method in READ_ONLY_HTTP_METHODS:
                return False
            if method in MUTATING_HTTP_METHODS:
                return True
            return None

        if server.kind == McpServerKind.NATIVE_MCP:
            tool = _find_tool(server.capability_manifest, mcp_tool)
            if tool is None:
                return None
            return _mutating_from_annotations(tool)

        if server.kind == McpServerKind.LOCAL:
            local = await _mutating.get_local_server(db, mcp_server_id)
            if local is None:
                return None
            tool = _find_tool(local.declared_manifest, mcp_tool)
            if tool is None:
                return None
            return _mutating_from_annotations(tool)

        if server.kind in (McpServerKind.ENVIRONMENT, McpServerKind.BUILTIN, McpServerKind.SERVICE):
            tool = _find_tool(await resolve_server_manifest(db, server), mcp_tool)
            if tool is None:
                return None
            return _mutating_from_annotations(tool)

        return None

    except Exception:
        logger.warning(
            "infer_mutating failed for mcp_server_id=%s mcp_tool=%r — returning None",
            mcp_server_id,
            mcp_tool,
            exc_info=True,
        )
        return None


async def _wrapper_row(db, server, memo: dict | None):
    """The wrapper sibling row of *server*; read once when a listing passes the same *memo*
    to every classifier it calls (the mutating and destructive columns of one
    listing share one statement)."""
    if memo is not None and "wrapper" in memo:
        return memo["wrapper"]
    row = await _mutating.get_wrapper_for_server(db, server.id)
    if memo is not None:
        memo["wrapper"] = row
    return row


async def _local_row(db, server, memo: dict | None):
    """The local sibling row of *server*; see ``_wrapper_row``."""
    if memo is not None and "local" in memo:
        return memo["local"]
    row = await _mutating.get_local_server(db, server.id)
    if memo is not None:
        memo["local"] = row
    return row


async def infer_mutating_for_listing(
    db: AsyncSession,
    server: McpServer,
    mcp_tools: list[str],
    *,
    memo: dict | None = None,
) -> dict[str, bool | None]:
    """Classify many tools on *server* with O(1) database statements.

    LISTING-ONLY companion to ``infer_mutating``, additive — nothing else
    calls it. Built for
    ``backend/services/mcp_servers.py::list_mcp_server_tools``, which used to call
    ``infer_mutating`` once per tool to render a
    candidate tool's classification in the admin skill editor. Every one of
    those per-tool calls re-resolved the SAME wrapper/local sibling row —
    ``db.get(McpServer, ...)`` is identity-mapped and free after the first
    call, but ``get_wrapper_for_server``/``get_local_server`` are plain
    ``select`` statements with no such caching, so a wrapper or local
    server with N tools issued N+1 statements to render one list (measured:
    10 tools -> 11 statements, 200 tools -> 201).

    Takes the caller's already-resolved *server* (no re-fetch — the caller
    already paid for it) and resolves the wrapper/local sibling row ONCE
    for the whole *mcp_tools* batch, then applies IDENTICAL classification
    rules to ``infer_mutating`` per name, so every returned value matches
    what N independent ``infer_mutating`` calls would have returned.
    ``native_mcp`` servers touch the database not at all (the manifest is
    already on *server*), matching ``infer_mutating``'s existing 0-extra-query
    behaviour for that kind.

    Do NOT call this from a per-call dispatch path, and do NOT change
    ``infer_mutating`` or ``_mutating_for_call``
    (``backend/agents/groups/base.py``) to reuse a value this function
    produced. ``infer_mutating``'s per-call fresh read is load-bearing at
    dispatch — see its own docstring, ``_mutating_for_call``'s docstring,
    and the test
    (``test_declared_tools.py::test_explicit_null_mutating_round_trips_as_null_and_is_refused_under_ceiling``),
    which specifically pins that a stale/cached classification must NOT be
    used at dispatch time. This function exists ONLY because a listing
    endpoint resolves the same server's sibling row once per tool within a
    single request/response cycle and gains nothing from repeating that
    query — it still issues the same statement(s) ``infer_mutating`` would
    for ONE tool, just once for the whole batch rather than once per tool.

    Never raises — logs a warning and returns ``None`` for every name in
    *mcp_tools* on unexpected errors, mirroring ``infer_mutating``'s
    fail-open contract.
    """
    try:
        if server.kind == McpServerKind.WRAPPER:
            wrapper = await _wrapper_row(db, server, memo)
            if wrapper is None or wrapper.transport != "http":
                return dict.fromkeys(mcp_tools)

            ops: list[dict] = wrapper.operations or []
            op_by_name = {o["name"]: o for o in ops if o.get("name")}

            result: dict[str, bool | None] = {}
            for name in mcp_tools:
                op = op_by_name.get(name)
                if op is None:
                    result[name] = None
                    continue
                method: str = (op.get("method") or "").upper()
                if method in READ_ONLY_HTTP_METHODS:
                    result[name] = False
                elif method in MUTATING_HTTP_METHODS:
                    result[name] = True
                else:
                    result[name] = None
            return result

        if server.kind == McpServerKind.NATIVE_MCP:
            result = {}
            for name in mcp_tools:
                tool = _find_tool(server.capability_manifest, name)
                result[name] = _mutating_from_annotations(tool) if tool is not None else None
            return result

        if server.kind == McpServerKind.LOCAL:
            local = await _local_row(db, server, memo)
            if local is None:
                return dict.fromkeys(mcp_tools)

            result = {}
            for name in mcp_tools:
                tool = _find_tool(local.declared_manifest, name)
                result[name] = _mutating_from_annotations(tool) if tool is not None else None
            return result

        if server.kind in (McpServerKind.ENVIRONMENT, McpServerKind.BUILTIN, McpServerKind.SERVICE):
            manifest = await resolve_server_manifest(db, server)
            result = {}
            for name in mcp_tools:
                tool = _find_tool(manifest, name)
                result[name] = _mutating_from_annotations(tool) if tool is not None else None
            return result

        return dict.fromkeys(mcp_tools)

    except Exception:
        logger.warning(
            "infer_mutating_for_listing failed for mcp_server_id=%s — returning None for all tools",
            server.id,
            exc_info=True,
        )
        return dict.fromkeys(mcp_tools)


async def reclassify_null_skills_for_server(db: AsyncSession, server_id: object) -> int:
    """Re-run ``infer_mutating`` for every unclassified declared tool on *server_id*.

    the classification lives on ``skill_tools.mutating`` (one
    row per declared ``(skill, server, tool)``), not ``skills.mutating``
    (dropped in migration 0083 — see its docstring for why the override
    moved to the join row). Only touches rows where ``mutating IS NULL`` —
    an explicit ``True``/``False`` (an admin override, or a prior inference)
    is NEVER overwritten. Only writes when ``infer_mutating`` returns a
    non-``None`` value.

    Intended to be called after a server's manifest changes (native manifest
    refresh, local server declared_manifest edit) so annotations published
    upstream propagate to already-declared tools without recreating them.

    Does NOT commit — callers are expected to be inside a transaction that
    commits afterward (mirrors the surrounding admin-endpoint pattern of one
    commit per request).

    Returns the number of ``skill_tools`` rows that were (re)classified.
    """
    tool_rows = await _mutating.unclassified_tools_for_server(db, server_id)

    classified = 0
    for row in tool_rows:
        inferred = await infer_mutating(db, server_id, row.mcp_tool)
        if inferred is not None:
            row.mutating = inferred
            classified += 1

    return classified


def _destructive_from_annotations(tool: dict | None) -> bool:
    """The MCP ``destructiveHint`` of one manifest entry: ``True``
    only when the tool says so and does not also say it is read-only. An entry
    with no annotation is **not** destructive - "Destructive tools only" asks
    about what a tool author or an admin has marked, never a guess."""
    if tool is None:
        return False
    annotations = tool.get("annotations")
    if not isinstance(annotations, dict):
        return False
    return (
        annotations.get("destructiveHint") is True and annotations.get("readOnlyHint") is not True
    )


async def infer_destructive_for_listing(
    db: AsyncSession, server: McpServer, mcp_tools: list[str], *, memo: dict | None = None
) -> dict[str, bool]:
    """Whether each of *mcp_tools* on *server* is destructive, with
    the sibling row resolved once: a wrapper's HTTP ``DELETE`` operation, else the
    manifest entry's ``destructiveHint`` (native, local, environment, service and
    built-in alike - the same lookup ``infer_mutating`` makes). Never raises; a
    failure reads as "not destructive" (the workspace default then decides on
    ``mutating`` alone).

    Unlike ``infer_mutating`` this is also what the dispatch path calls, once per
    call that needs it - a listing and a dispatch must agree, so there is one
    implementation."""
    try:
        if server.kind == McpServerKind.WRAPPER:
            wrapper = await _wrapper_row(db, server, memo)
            if wrapper is None or wrapper.transport != "http":
                return dict.fromkeys(mcp_tools, False)
            op_by_name = {o["name"]: o for o in (wrapper.operations or []) if o.get("name")}
            return {
                name: str((op_by_name.get(name) or {}).get("method") or "").upper() == "DELETE"
                for name in mcp_tools
            }
        if server.kind == McpServerKind.NATIVE_MCP:
            manifest = server.capability_manifest
        elif server.kind == McpServerKind.LOCAL:
            local = await _local_row(db, server, memo)
            manifest = local.declared_manifest if local is not None else None
        elif server.kind in (
            McpServerKind.ENVIRONMENT,
            McpServerKind.BUILTIN,
            McpServerKind.SERVICE,
        ):
            manifest = await resolve_server_manifest(db, server)
        else:
            return dict.fromkeys(mcp_tools, False)
        return {
            name: _destructive_from_annotations(_find_tool(manifest, name)) for name in mcp_tools
        }
    except Exception:
        logger.warning(
            "infer_destructive failed for mcp_server_id=%s — treating as not destructive",
            server.id,
            exc_info=True,
        )
        return dict.fromkeys(mcp_tools, False)


async def infer_destructive(db: AsyncSession, mcp_server_id: object, mcp_tool: str) -> bool:
    """Whether the one tool is destructive; see
    ``infer_destructive_for_listing``. ``False`` for an unknown server."""
    server = await _mutating.get_mcp_server(db, mcp_server_id)
    if server is None:
        return False
    return (await infer_destructive_for_listing(db, server, [mcp_tool])).get(mcp_tool, False)
