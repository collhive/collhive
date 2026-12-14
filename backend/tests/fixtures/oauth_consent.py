"""Shared helper for tests that drive an MCP OAuth consent end to end.

The callback stores no token: it 303s to the done page with a
one-time claim handle in the URL fragment, and the app that started the
consent claims it (``POST /api/oauth/consents/claim``). ``claim_from_callback``
does that second half for a test that has the callback's response.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs

from httpx import AsyncClient, Response

CLAIM_URL = "/api/oauth/consents/claim"


def claim_handle_from_callback(callback: Response) -> str:
    """The claim handle in a successful callback's redirect (303, fragment)."""
    assert callback.status_code == 303, callback.text
    path, _, fragment = callback.headers["location"].partition("#")
    assert path.endswith("/done"), path
    return parse_qs(fragment)["collhive_claim"][0]


async def claim_from_callback(client: AsyncClient, callback: Response) -> dict:
    """Claim the consent a successful callback completed, as *client*'s user."""
    claimed = await client.post(CLAIM_URL, json={"handle": claim_handle_from_callback(callback)})
    assert claimed.status_code == 200, claimed.text
    return claimed.json()


def stream_via_post(post: Any) -> Callable[..., Any]:
    """A ``client.stream(method, url, **kw)`` stand-in that delegates to a
    mocked ``post(url, **kw)`` (the token request streams its
    reply to bound it). Tests that mock ``httpx.AsyncClient`` with an
    ``AsyncMock`` keep asserting on ``mock_http.post`` — set
    ``mock_http.stream = stream_via_post(mock_http.post)``."""

    @asynccontextmanager
    async def _stream(method: str, url: str, **kwargs: Any) -> AsyncIterator[Response]:
        yield await post(url, **kwargs)

    return _stream
