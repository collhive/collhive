"""Marks each HTTP/WebSocket request as the holder of the database connections
and calls it makes.

A pure ASGI middleware, so the ``ContextVar`` it sets reaches the endpoint in
the same task context. The user is unknown at this layer (``None``). The route
is matched after this middleware ran, so the holder keeps the ASGI scope and the
route TEMPLATE (``GET /api/conversations/{conversation_id}``, never the raw
path, whose ids would land in the label) is read when the holder is resolved;
a request no route matched is labelled ``<METHOD> unmatched``.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

from backend.activity.holder import Holder, HolderKind, holder_scope


class ActivityHolderMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        with holder_scope(Holder(kind=HolderKind.REQUEST, scope=scope)):
            await self.app(scope, receive, send)
