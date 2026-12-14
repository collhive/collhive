"""``fetch_manifest`` validates ``tools/list`` and follows its pagination.

The real ``fetch_manifest`` runs against a fake upstream
(``backend.tests.fixtures.fake_tools_list``): only the HTTP transport is fake.
"""

from __future__ import annotations

import inspect

import httpx
import pytest

from backend.constants import MANIFEST_MAX_PAGES, MANIFEST_TOTAL_TIMEOUT_S
from backend.mcp_client.manifest import ManifestFetchError, fetch_manifest
from backend.tests.fixtures.fake_tools_list import FakeToolsListServer

URL = "https://mcp.example.com/mcp"
# A marker carried by every malformed answer: it must never reach the error message.
BODY_MARKER = "SECRET-BODY-MARKER"


def _tool(name: str, **extra) -> dict:
    return {"name": name, "inputSchema": {"type": "object"}, **extra}


@pytest.mark.asyncio
async def test_a_valid_answer_is_returned_as_sent_with_unknown_fields_kept(monkeypatch):
    answer = {
        "tools": [
            {
                "name": "search",
                "title": "Search",
                "description": "Finds things",
                "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                "outputSchema": {"type": "object"},
                "annotations": {"readOnlyHint": True, "x-vendor-hint": "kept"},
                "_meta": {"vendor": 1},
                "x-unknown": [1, 2],
            },
            # inputSchema of any object shape: `type` is not enforced.
            {"name": "bare", "inputSchema": {}},
        ],
        "_meta": {"page": "only"},
    }
    FakeToolsListServer([answer]).install(monkeypatch)

    manifest = await fetch_manifest(URL)

    assert manifest == answer
    # No defaults added for fields the server did not send.
    assert set(manifest["tools"][1]) == {"name", "inputSchema"}
    assert "nextCursor" not in manifest


@pytest.mark.asyncio
async def test_the_request_is_unchanged_for_a_single_page(monkeypatch):
    server = FakeToolsListServer([{"tools": []}]).install(monkeypatch)

    await fetch_manifest(URL, auth_headers={"Authorization": "Bearer k"})

    assert server.requests == [{"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1}]
    assert server.urls == [URL]


@pytest.mark.parametrize(
    ("result", "location"),
    [
        # A non-object `result` breaks the JSON-RPC envelope itself, which the
        # MCP SDK validates first (its wording, in JSON mode).
        (BODY_MARKER, "result: Input should be an object"),
        ([BODY_MARKER], "result: Input should be an object"),
        ({"other": BODY_MARKER}, "result.tools: Field required"),
        ({"tools": None, "x": BODY_MARKER}, "result.tools: Input should be a valid list"),
        ({"tools": {"name": BODY_MARKER}}, "result.tools: Input should be a valid list"),
        (
            {"tools": [_tool("ok"), {"inputSchema": {}, "description": BODY_MARKER}]},
            "result.tools.1.name: Field required",
        ),
        (
            {"tools": [{"name": "", "inputSchema": {}, "description": BODY_MARKER}]},
            "result.tools.0.name: String should have at least 1 character",
        ),
        (
            {"tools": [{"name": "t", "description": BODY_MARKER}]},
            "result.tools.0.inputSchema: Field required",
        ),
        (
            {"tools": [{"name": "t", "inputSchema": BODY_MARKER}]},
            "result.tools.0.inputSchema: Input should be a valid dictionary",
        ),
        (
            {"tools": [{"name": "t", "inputSchema": [BODY_MARKER]}]},
            "result.tools.0.inputSchema: Input should be a valid dictionary",
        ),
    ],
    ids=[
        "result-a-string",
        "result-a-list",
        "tools-missing",
        "tools-null",
        "tools-not-a-list",
        "entry-without-name",
        "entry-with-empty-name",
        "entry-without-inputSchema",
        "inputSchema-a-string",
        "inputSchema-a-list",
    ],
)
@pytest.mark.asyncio
async def test_a_malformed_answer_is_rejected_naming_the_location_not_the_body(
    monkeypatch, result, location
):
    FakeToolsListServer([result]).install(monkeypatch)

    with pytest.raises(ManifestFetchError) as exc_info:
        await fetch_manifest(URL)

    message = str(exc_info.value)
    assert URL in message
    assert location in message
    assert BODY_MARKER not in message


@pytest.mark.asyncio
async def test_a_missing_result_is_rejected(monkeypatch):
    FakeToolsListServer(
        [httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "note": BODY_MARKER})]
    ).install(monkeypatch)

    # A response without `result` is not a JSON-RPC response —
    # the SDK's envelope check names the missing field.
    with pytest.raises(ManifestFetchError, match="result: Field required") as exc_info:
        await fetch_manifest(URL)
    assert BODY_MARKER not in str(exc_info.value)


@pytest.mark.asyncio
async def test_a_response_that_is_not_a_json_object_is_rejected(monkeypatch):
    FakeToolsListServer([httpx.Response(200, json=[BODY_MARKER])]).install(monkeypatch)

    with pytest.raises(ManifestFetchError) as exc_info:
        await fetch_manifest(URL)

    assert "not a JSON-RPC object" in str(exc_info.value)
    assert BODY_MARKER not in str(exc_info.value)


@pytest.mark.asyncio
async def test_a_json_rpc_error_is_still_reported(monkeypatch):
    FakeToolsListServer(
        [httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -1}})]
    ).install(monkeypatch)

    with pytest.raises(ManifestFetchError, match="JSON-RPC error"):
        await fetch_manifest(URL)


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pages_are_followed_and_merged_in_order(monkeypatch):
    server = FakeToolsListServer(
        [
            {"tools": [_tool("a"), _tool("b")], "nextCursor": "page-2", "_meta": {"first": 1}},
            {"tools": [_tool("c")], "nextCursor": "page-3"},
            {"tools": [_tool("d")]},
        ]
    ).install(monkeypatch)

    manifest = await fetch_manifest(URL, auth_headers={"Authorization": "Bearer k"})

    assert [t["name"] for t in manifest["tools"]] == ["a", "b", "c", "d"]
    # The first page's own fields are kept; the cursor is pagination state, not stored.
    assert manifest == {
        "tools": [_tool("a"), _tool("b"), _tool("c"), _tool("d")],
        "_meta": {"first": 1},
    }
    assert [r["params"] for r in server.requests] == [
        {},
        {"cursor": "page-2"},
        {"cursor": "page-3"},
    ]
    assert {r["method"] for r in server.requests} == {"tools/list"}


@pytest.mark.asyncio
async def test_a_malformed_later_page_rejects_the_whole_fetch(monkeypatch):
    FakeToolsListServer(
        [{"tools": [_tool("a")], "nextCursor": "p2"}, {"tools": [{"name": "b"}]}]
    ).install(monkeypatch)

    with pytest.raises(ManifestFetchError, match="result.tools.0.inputSchema: Field required"):
        await fetch_manifest(URL)


@pytest.mark.asyncio
async def test_more_pages_than_the_cap_fail_rather_than_store_a_partial_list(monkeypatch):
    def endless(body: dict) -> dict:
        page = int(body["params"].get("cursor", "0"))
        return {"tools": [_tool(f"t{page}")], "nextCursor": str(page + 1)}

    server = FakeToolsListServer(endless).install(monkeypatch)

    with pytest.raises(ManifestFetchError, match=f"more than {MANIFEST_MAX_PAGES} pages"):
        await fetch_manifest(URL)
    assert len(server.requests) == MANIFEST_MAX_PAGES


@pytest.mark.asyncio
async def test_exactly_the_cap_is_accepted(monkeypatch):
    def pages(body: dict) -> dict:
        page = int(body["params"].get("cursor", "1"))
        if page == MANIFEST_MAX_PAGES:
            return {"tools": [_tool(f"t{page}")]}
        return {"tools": [_tool(f"t{page}")], "nextCursor": str(page + 1)}

    FakeToolsListServer(pages).install(monkeypatch)

    manifest = await fetch_manifest(URL)

    assert len(manifest["tools"]) == MANIFEST_MAX_PAGES


@pytest.mark.asyncio
async def test_a_repeating_cursor_is_an_error(monkeypatch):
    server = FakeToolsListServer(
        [
            {"tools": [_tool("a")], "nextCursor": "x"},
            {"tools": [_tool("b")], "nextCursor": "y"},
            {"tools": [_tool("c")], "nextCursor": "x"},
        ]
    ).install(monkeypatch)

    with pytest.raises(ManifestFetchError, match="repeated a pagination cursor"):
        await fetch_manifest(URL)
    assert len(server.requests) == 3


@pytest.mark.parametrize("pages", [1, 3])
@pytest.mark.asyncio
async def test_an_empty_cursor_ends_the_list(monkeypatch, pages):
    """A server answering ``nextCursor: ""`` is read as "no more pages", not
    followed (it would repeat the same empty cursor forever)."""
    server = FakeToolsListServer(
        [{"tools": [_tool(f"t{i}")], "nextCursor": ""} for i in range(pages)]
    ).install(monkeypatch)

    manifest = await fetch_manifest(URL)

    assert len(server.requests) == 1
    assert manifest == {"tools": [_tool("t0")]}


# ---------------------------------------------------------------------------
# The whole-fetch deadline
# ---------------------------------------------------------------------------


def test_the_default_whole_fetch_deadline_is_the_constant():
    default = inspect.signature(fetch_manifest).parameters["total_timeout_s"].default
    assert default == MANIFEST_TOTAL_TIMEOUT_S == 30.0


@pytest.mark.asyncio
async def test_a_fetch_slower_than_the_deadline_across_pages_fails(monkeypatch):
    server = FakeToolsListServer(
        [
            {"tools": [_tool("a")], "nextCursor": "2"},
            {"tools": [_tool("b")], "nextCursor": "3"},
            {"tools": [_tool("c")]},
        ],
        delays={1: 1.0},
    ).install(monkeypatch)

    with pytest.raises(ManifestFetchError) as exc_info:
        await fetch_manifest(URL, total_timeout_s=0.2)

    assert str(exc_info.value) == (f"tools/list from {URL!r} took longer than 0.2s across pages")
    assert len(server.requests) == 2


@pytest.mark.asyncio
async def test_a_fast_paginated_fetch_under_the_deadline_merges(monkeypatch):
    FakeToolsListServer(
        [
            {"tools": [_tool("a")], "nextCursor": "2"},
            {"tools": [_tool("b")], "nextCursor": "3"},
            {"tools": [_tool("c")]},
        ],
        delays={1: 0.01},
    ).install(monkeypatch)

    manifest = await fetch_manifest(URL, total_timeout_s=2.0)

    assert [t["name"] for t in manifest["tools"]] == ["a", "b", "c"]
