import logging

from packaging.version import InvalidVersion, Version
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from backend.services.tenant_config import get_version_config

logger = logging.getLogger(__name__)

_VERSION_HEADER = "X-CollHive-App-Version"
_MIN_VERSION_HEADER = "X-CollHive-Min-Version"


class VersionEnforcementMiddleware(BaseHTTPMiddleware):
    """Block requests from Electron clients running below tenant_config.min_app_version.

    Requests without X-CollHive-App-Version (e.g. Admin Portal, web chat) pass through
    unchanged when no min_app_version is set. Non-semver identifiers such as
    "web-latest" always pass through — they cannot be compared to a numeric minimum.
    If tenant_config has no min_app_version set, all versions are allowed.
    """

    async def dispatch(self, request: Request, call_next):
        # Exempt GET /api/tenant/config — stale clients need this to render upgrade screen
        if request.method == "GET" and request.url.path == "/api/tenant/config":
            return await call_next(request)

        # Exempt the inbound automation webhook endpoint — the caller is an external service/script,
        # not a CollHive
        # client, so it cannot be expected to send X-CollHive-App-Version.
        # This route is already exempt from CollHive bearer/session auth (see
        # backend/api/automation_webhooks.py's module docstring); auth there
        # is solely the per-webhook secret.
        if request.url.path.startswith("/api/automations/webhooks/"):
            return await call_next(request)

        min_version_str, support_email = await self._fetch_version_config()
        if not min_version_str:
            return await call_next(request)

        app_version_str = request.headers.get(_VERSION_HEADER)
        if not app_version_str:
            # Missing version header with min_version set = defensive 426
            return JSONResponse(
                status_code=426,
                content={
                    "detail": "Client version outdated. Please update your app.",
                    "min_version": min_version_str,
                    "support_email": support_email,
                },
                headers={_MIN_VERSION_HEADER: min_version_str},
            )

        try:
            if Version(app_version_str) < Version(min_version_str):
                return JSONResponse(
                    status_code=426,
                    content={
                        "detail": "Client version outdated. Please update your app.",
                        "min_version": min_version_str,
                        "support_email": support_email,
                    },
                    headers={_MIN_VERSION_HEADER: min_version_str},
                )
        except InvalidVersion:
            # Non-semver identifiers (e.g. "web-latest") always pass through.
            pass

        return await call_next(request)

    async def _fetch_version_config(self) -> tuple[str | None, str | None]:
        # Fail-open lives HERE, not in the service: a version
        # check that starts throwing must never 500 every request in the app.
        # get_version_config() propagates any DB/connection failure; this is
        # the one caller that knows the correct response to that failure is
        # "allow the request" — see that function's docstring for why the
        # "no row" / "row present but min_app_version NULL" cases do NOT
        # reach this except (both already return (None, None) from the
        # service, matching pre-refactor behaviour exactly).
        try:
            return await get_version_config()
        except Exception:
            logger.exception("Failed to fetch tenant_config for version check — allowing request")
            return None, None
