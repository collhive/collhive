"""Shared OIDC discovery + JWKS caching layer.

Both the employee web app's PKCE flow (api/auth_web.py) and the Bearer-JWT validation
path (auth/jwt.py) read OIDC configuration from here so there is exactly one
source of truth: tenant_config in the database.

Public API
----------
load_oidc_settings(db)      — read tenant_config, return OidcSettings | None
discover(issuer)            — cached fetch of the OIDC discovery document
get_jwks_client(jwks_uri)   — cached PyJWKClient keyed by JWKS URI
clear_oidc_cache()          — clear both caches (called after admin PATCH)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from fastapi import HTTPException, status
from jwt import PyJWKClient

from backend.services import _auth_shared

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# ── In-process caches ────────────────────────────────────────────────────────
# Keyed by issuer URL; values are the raw discovery dict.
_discovery_cache: dict[str, dict] = {}

# Keyed by JWKS URI; values are PyJWKClient instances.
_jwks_clients: dict[str, PyJWKClient] = {}


# ── Data model ───────────────────────────────────────────────────────────────


@dataclass
class OidcSettings:
    """OIDC configuration read from tenant_config."""

    issuer: str
    client_id: str
    scopes: str
    # audience for Bearer access-token validation; falls back to client_id when None.
    audience: str


# ── Public helpers ────────────────────────────────────────────────────────────


async def load_oidc_settings(db: AsyncSession) -> OidcSettings | None:
    """Return OIDC settings from tenant_config, or None if not yet configured.

    None is the signal for callers to return a 401/503 "OIDC not configured"
    response — the caller decides which status code is appropriate.
    """
    cfg = await _auth_shared.get_tenant_config(db)

    if cfg is None or not cfg.oidc_issuer or not cfg.oidc_client_id:
        return None

    audience = cfg.oidc_audience if cfg.oidc_audience else cfg.oidc_client_id

    return OidcSettings(
        issuer=cfg.oidc_issuer,
        client_id=cfg.oidc_client_id,
        scopes=cfg.oidc_scopes or "openid email profile",
        audience=audience,
    )


async def discover(issuer: str) -> dict:
    """Fetch (and cache) the OIDC discovery document for *issuer*.

    Raises HTTPException(503) if the IdP is unreachable or returns a non-200
    response.  Caches by normalized issuer URL so subsequent calls within the
    same process are free.
    """
    key = issuer.rstrip("/")
    if key in _discovery_cache:
        return _discovery_cache[key]

    url = key + "/.well-known/openid-configuration"
    logger.debug("Fetching OIDC discovery document: %s", url)
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            resp = await http.get(url)
    except httpx.RequestError as exc:
        logger.warning("OIDC discovery request failed for %s: %s", url, exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "OIDC discovery failed: IdP unreachable",
        ) from exc

    if resp.status_code != 200:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"OIDC discovery failed: IdP returned HTTP {resp.status_code}",
        )

    doc = resp.json()
    _discovery_cache[key] = doc
    logger.debug("Cached OIDC discovery for issuer=%s", issuer)
    return doc


def get_jwks_client(jwks_uri: str) -> PyJWKClient:
    """Return (and cache) a PyJWKClient for *jwks_uri*.

    PyJWKClient itself caches signing keys; this wrapper avoids creating a new
    instance on every request.
    """
    if jwks_uri not in _jwks_clients:
        _jwks_clients[jwks_uri] = PyJWKClient(jwks_uri, cache_keys=True)
    return _jwks_clients[jwks_uri]


def clear_oidc_cache() -> None:
    """Clear both the discovery and JWKS client caches.

    Called by the admin PATCH endpoint whenever oidc_issuer is updated so the
    new IdP configuration takes effect immediately without a process restart.
    """
    _discovery_cache.clear()
    _jwks_clients.clear()
    logger.info("OIDC cache cleared (discovery + JWKS clients)")
