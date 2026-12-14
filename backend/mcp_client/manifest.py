"""MCP capability manifest fetcher.

Calls tools/list on an MCP server and returns the validated result dict. The
wire protocol (Streamable HTTP or legacy HTTP+SSE, ``initialize``, one
session per page) is ``backend.mcp_client.transport``'s; this module
owns pagination, validation and the whole-fetch deadline. The result is
stored in mcp_servers.capability_manifest so agents can read it without
hitting the server on every turn.

every page of the answer is validated against ``ListToolsResult``
before anything is returned, so a writer never stores a malformed manifest —
an answer that fails validation raises ``ManifestFetchError`` and every writer
keeps the previous manifest. ``nextCursor`` pagination is followed up to
``MANIFEST_MAX_PAGES``.
"""

import asyncio
import logging
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError

from backend.constants import MANIFEST_MAX_PAGES, MANIFEST_TOTAL_TIMEOUT_S
from backend.mcp_client import transport
from backend.mcp_client.transport import McpTimeouts, McpTransportError

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 10.0


class ManifestFetchError(Exception):
    """Raised when tools/list fails, returns a JSON-RPC error, or returns an
    answer that is not a valid ``ListToolsResult``.

    ``status_code`` is the upstream's HTTP status when it answered with an
    HTTP error, else ``None`` (a 401 on an admin's own OAuth
    token means "reconnect", not a broken server).
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class Tool(BaseModel):
    """One entry of a ``tools/list`` result (MCP spec ``Tool``).

    Field names are the wire-format keys, so a dump reproduces what the
    server sent. Unknown keys are kept. ``inputSchema`` is required and must
    be an object (its ``type`` is not enforced). The other known fields are
    optional, but typed when present: ``title`` and ``description`` must be
    strings, ``annotations`` and ``outputSchema`` objects (the annotation
    hints themselves are not type-checked).
    """

    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1)
    inputSchema: dict[str, Any]
    title: str | None = None
    description: str | None = None
    annotations: dict[str, Any] | None = None
    outputSchema: dict[str, Any] | None = None


class ListToolsResult(BaseModel):
    """The JSON-RPC ``result`` of one ``tools/list`` page (MCP spec).

    Unknown keys are kept. ``nextCursor`` names the next page, if any.
    """

    model_config = ConfigDict(extra="allow")

    tools: list[Tool]
    nextCursor: str | None = None


def _first_error(exc: PydanticValidationError) -> str:
    """``<location>: <message>`` of the first validation error only — never
    the input value, so no part of the upstream body reaches the message."""
    err = exc.errors()[0]
    location = ".".join(["result", *(str(part) for part in err["loc"])])
    return f"{location}: {err['msg']}"


async def _fetch_page(
    base_url: str,
    headers: dict[str, str],
    cursor: str | None,
    timeouts: McpTimeouts,
) -> ListToolsResult:
    """Fetch one ``tools/list`` page and return its validated result."""
    try:
        result = await transport.list_tools(base_url, headers, timeouts=timeouts, cursor=cursor)
    except McpTransportError as exc:
        raise _page_error(base_url, exc, timeouts.total_s) from None

    try:
        return ListToolsResult.model_validate(result)
    except PydanticValidationError as exc:
        raise ManifestFetchError(
            f"tools/list returned an invalid answer from {base_url!r}: {_first_error(exc)}"
        ) from None


def _page_error(base_url: str, exc: McpTransportError, total_s: float) -> Exception:
    """The error ``fetch_manifest`` raises for a failed page — the earlier
    contract: an ``httpx`` transport exception as-is, else a
    ``ManifestFetchError`` (``status_code`` set for an HTTP error)."""
    if exc.transport_error is not None:
        return exc.transport_error
    if exc.kind == "http":
        return ManifestFetchError(
            f"tools/list returned HTTP {exc.status_code} from {base_url!r}",
            status_code=exc.status_code,
        )
    if exc.kind == "rpc":
        return ManifestFetchError(
            f"tools/list JSON-RPC error from {base_url!r}: "
            f"{{'code': {exc.rpc_code}, 'message': {exc.detail!r}}}"
        )
    if exc.kind == "timeout":
        return ManifestFetchError(
            f"tools/list from {base_url!r} took longer than {total_s:g}s across pages"
        )
    if exc.kind == "transport":
        return ManifestFetchError(f"tools/list from {base_url!r} failed: {exc.detail}")
    return ManifestFetchError(f"tools/list returned an invalid answer from {base_url!r}: {exc}")


async def fetch_manifest(
    base_url: str,
    *,
    auth_headers: dict[str, str] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    total_timeout_s: float = MANIFEST_TOTAL_TIMEOUT_S,
) -> dict:
    """Fetch tools/list from an MCP server and return the validated result dict.

    The returned dict is the ``ListToolsResult`` dump in wire-format keys:
    ``{"tools": [{"name": ..., "inputSchema": ..., ...}, ...]}`` plus any
    unknown fields the server sent on the first page. When the server
    paginates (``nextCursor``), every page is fetched with
    ``params: {"cursor": ...}`` and the tools merged in order; an absent or
    empty ``nextCursor`` ends the list. The returned dict never carries
    ``nextCursor``.

    *timeout_s* bounds each HTTP operation; *total_timeout_s* bounds the
    whole fetch across every page.

    Raises ManifestFetchError on HTTP errors, JSON-RPC error responses, an
    answer that fails validation (naming the first error's location and
    message, never the body), more than ``MANIFEST_MAX_PAGES`` pages, a
    non-empty cursor the server already returned, or the whole fetch taking
    longer than *total_timeout_s*.
    Raises httpx.TimeoutException / httpx.ConnectError on transport failures.

    Every page is its own MCP session carrying *auth_headers* — this call's
    own credential, never a shared client.
    """
    headers = dict(auth_headers or {})
    timeouts = McpTimeouts(http_s=timeout_s, total_s=total_timeout_s)

    try:
        async with asyncio.timeout(total_timeout_s):
            return await _fetch_all_pages(base_url, headers, timeouts)
    except TimeoutError:
        raise ManifestFetchError(
            f"tools/list from {base_url!r} took longer than {total_timeout_s:g}s across pages"
        ) from None


async def _fetch_all_pages(base_url: str, headers: dict[str, str], timeouts: McpTimeouts) -> dict:
    """Follow ``nextCursor`` from the first page and return the merged dump."""
    merged: dict[str, Any] | None = None
    tools: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None

    for _page in range(MANIFEST_MAX_PAGES):
        result = await _fetch_page(base_url, headers, cursor, timeouts)
        dump = result.model_dump(exclude_unset=True)
        tools.extend(dump.pop("tools"))
        dump.pop("nextCursor", None)
        if merged is None:
            merged = dump

        cursor = result.nextCursor
        if not cursor:  # absent or "" — both end the list
            merged["tools"] = tools
            return merged
        if cursor in seen_cursors:
            raise ManifestFetchError(f"tools/list from {base_url!r} repeated a pagination cursor")
        seen_cursors.add(cursor)

    raise ManifestFetchError(
        f"tools/list from {base_url!r} returned more than {MANIFEST_MAX_PAGES} pages"
    )


def manifest_tools(manifest: object) -> list[dict]:
    """The usable tool entries of a stored ``tools/list`` manifest — the ONE
    tolerant reading every consumer goes through.

    ``fetch_manifest`` validates what it returns, but rows
    stored before that (and any manifest not written by it) can be anything
    JSON. A manifest that is not a dict, or whose ``tools`` is not a list,
    has no tools; an entry that is not a dict or has no non-empty string
    ``name`` is skipped on its own, never taking the rest of the list with
    it. Never raises.
    """
    if not isinstance(manifest, dict):
        return []
    tools = manifest.get("tools")
    if not isinstance(tools, list):
        return []
    return [
        t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"]
    ]


def manifest_tool_names(manifest: object) -> set[str]:
    """The tool names a stored manifest lists (see ``manifest_tools``)."""
    return {t["name"] for t in manifest_tools(manifest)}


def tool_in_manifest(manifest: dict | None, tool_name: str) -> bool:
    """Return True if tool_name is listed in the manifest, or if no manifest is cached."""
    if manifest is None:
        return True  # no manifest yet — optimistic, let the call proceed
    return tool_name in manifest_tool_names(manifest)
