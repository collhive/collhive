"""Unit test: the version-enforcement middleware fails OPEN.

``VersionEnforcementMiddleware._fetch_version_config`` used to open its own
``AsyncSessionLocal`` directly; it now calls the session-owning
``backend.services.tenant_config.get_version_config()``. This file locks in
the one property that matters most about that move: a database failure
while reading ``tenant_config`` must still let the request through, never
502/500 the whole app. The pre-existing
``backend/tests/integration/test_version_middleware.py`` covers version
*comparison* logic and a raw DB read of ``tenant_config``, but never drove
an actual HTTP request through the middleware and had NO coverage of the
fail-open branch at all — this file is that missing coverage.

Uses the ``backend/services/_session.py`` seam (a factory whose session
raises on ``__aenter__``) instead of a real database — precisely what that
seam is for. No real Postgres involved, so this lives in
``backend/tests/unit/``, not ``integration/``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from backend.middleware.version import VersionEnforcementMiddleware
from backend.services._session import override_session_factory


class _ExplodingSession:
    async def __aenter__(self):
        raise RuntimeError("simulated DB outage")

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


def _exploding_factory() -> _ExplodingSession:
    return _ExplodingSession()


def _make_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(VersionEnforcementMiddleware)

    @app.get("/api/whatever")
    async def whatever() -> dict:
        return {"ok": True}

    return app


@pytest.mark.asyncio
async def test_request_proceeds_when_tenant_config_read_fails():
    """The whole safety argument this middleware exists to preserve: a broken
    database must degrade to "no minimum enforced", never a 500/502 on every
    request in the app."""
    app = _make_app()

    with override_session_factory(_exploding_factory):  # type: ignore[arg-type]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/whatever", headers={"X-CollHive-App-Version": "1.0.0"})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


@pytest.mark.asyncio
async def test_request_proceeds_when_no_version_header_sent_and_db_fails():
    """Fail-open must hold even without a client version header — the request
    must not fall into the "missing header + min_version set" 426 branch,
    because the failed read means min_version_str is None."""
    app = _make_app()

    with override_session_factory(_exploding_factory):  # type: ignore[arg-type]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/whatever")

    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_stale_client_is_still_blocked_through_the_new_service_call():
    """Sanity check the OTHER branch: a refactor that accidentally always
    fails open (e.g. by swallowing errors inside get_version_config() itself)
    would pass the two tests above for the wrong reason. Patches
    get_version_config as imported into backend.middleware.version — patch
    where imported, per docs/claude-roles/CLAUDE-CODER.md."""
    app = _make_app()

    with patch(
        "backend.middleware.version.get_version_config",
        new=AsyncMock(return_value=("2.0.0", "support@example.com")),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/whatever", headers={"X-CollHive-App-Version": "1.0.0"})

    assert resp.status_code == 426
    body = resp.json()
    assert body["min_version"] == "2.0.0"
    assert body["support_email"] == "support@example.com"
