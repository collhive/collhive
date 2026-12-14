"""Return-URL scheme allowlist for native (mobile/Electron) auth flows.

Extracted from ``backend/api/oauth_mcp.py`` so both the MCP OAuth flow and the
unified OIDC native-auth flow share the same validation logic.

Rules:
  collhive://   — always allowed (production Electron builds, standalone mobile)
  exp://      — allowed only for local development: ``DEV_AUTH_BYPASS`` on
                (which the backend already refuses in production). An ``exp://`` URL names any
                host's Expo project, so on
                a staging or other non-production deployment a user could
                register ``exp://attacker-host/...`` and have another person's
                Expo Go load the attacker's project with the consent's claim
                handle (or a native login code). Outside dev, ``collhive://`` only.
"""

from fastapi import HTTPException, status

from backend.constants import (
    DEFAULT_DEV_AUTH_BYPASS,
    ENV_DEV_AUTH_BYPASS,
    ENV_ENVIRONMENT,
    env_bool,
    env_str,
)

# Schemes allowed unconditionally.
_ALWAYS_ALLOWED_SCHEMES = ("collhive://",)
# Schemes allowed only for local development (the dev auth bypass on).
_DEV_ONLY_SCHEMES = ("exp://",)


def _is_production() -> bool:
    return env_str(ENV_ENVIRONMENT, "").lower() in ("production", "prod")


def _dev_schemes_allowed() -> bool:
    """``exp://`` only with ``DEV_AUTH_BYPASS`` on, and never in production."""
    return env_bool(ENV_DEV_AUTH_BYPASS, DEFAULT_DEV_AUTH_BYPASS) and not _is_production()


def validate_return_url_scheme(return_url: str) -> None:
    """Raise HTTPException 422 if *return_url* scheme is not on the allowlist.

    collhive:// is always allowed.
    exp:// is allowed only with DEV_AUTH_BYPASS on (local development).
    """
    for scheme in _ALWAYS_ALLOWED_SCHEMES:
        if return_url.startswith(scheme):
            return
    for scheme in _DEV_ONLY_SCHEMES:
        if return_url.startswith(scheme):
            if _dev_schemes_allowed():
                return
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Return URL scheme {scheme!r} is allowed only for local development "
                    "(DEV_AUTH_BYPASS=true). Use collhive:// for standalone builds."
                ),
            )
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Return URL must start with collhive:// (or exp:// with DEV_AUTH_BYPASS=true).",
    )
