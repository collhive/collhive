"""OAuth 2.0 Authorization Code callback and consent management endpoints.

the initiating app claims the result. The callback is
unauthenticated, so it never stores a token: it exchanges the code, keeps the
result unclaimed on the pending row and hands a one-time claim handle to the
completing window only — a 303 to ``/api/oauth/mcp/{id}/done#collhive_claim=…``
(the popup posts it to its CollHive opener, the desktop app reads it from its own
window's URL) or, for a registered mobile return URL, a 302 to that URL with
the handle in the fragment. ``POST /api/oauth/consents/claim`` (authenticated)
stores the token for the user who started the consent and nobody else.
"""

import logging
import uuid as uuid_module
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from backend.auth.jwt import get_current_user
from backend.auth.native_return import validate_return_url_scheme
from backend.constants import OAUTH_CLAIM_PARAM
from backend.oauth.consent import TokenExchangeFailed, render_oauth_done, render_oauth_error
from backend.schemas.oauth_consent import (
    OAuthConsentClaimRefusedResponse,
    OAuthConsentClaimRequest,
    OAuthConsentClaimResponse,
)
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.oauth_consent import (
    claim_consent_result,
    complete_consent_flow,
    consent_message_origins,
    get_mobile_return_url,
    record_consent_declined,
)
from backend.services.oauth_consent import (
    register_mobile_return_url as register_mobile_return_url_service,
)

logger = logging.getLogger(__name__)

# The callback pages hold the claim handle (in a fragment) or nothing; never
# cache or leak a referrer from them.
_PAGE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

router = APIRouter(prefix="/api/oauth/mcp", tags=["oauth-mcp"])

# Separate router for /api/oauth/pending/* endpoints (no /mcp segment).
pending_router = APIRouter(prefix="/api/oauth", tags=["oauth-mcp"])


class MobileReturnUrlBody(BaseModel):
    """Request body for registering a native return URL against a pending OAuth state."""

    return_url: str


@pending_router.post(
    "/pending/{state}/mobile-return",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def register_mobile_return_url(
    state: str,
    body: MobileReturnUrlBody,
    current_user: Annotated[Actor, Depends(get_current_user)],
) -> None:
    """Register a native deep-link return URL against a pending OAuth consent state.

    Called by the mobile client before opening the auth session sheet so the
    backend callback can 302-redirect to the app instead of rendering postMessage HTML.
    """
    validate_return_url_scheme(body.return_url)

    try:
        state_uuid = uuid_module.UUID(state)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Pending consent not found"
        ) from exc

    try:
        await register_mobile_return_url_service(state_uuid, current_user.id, body.return_url)
    except NotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Pending consent not found"
        ) from exc
    logger.info("Mobile return URL registered for state %s by user %s", state, current_user.id)


async def _message_origins(request: Request) -> list[str]:
    """The CollHive origins the callback pages may post to — the
    backend's resolved CORS allowlist (``create_app`` keeps it on
    ``app.state``) plus the tenant URLs and the admin portal's origin."""
    return await consent_message_origins(getattr(request.app.state, "cors_origins", ()))


def _error_page(message: str, sid: str, origins: list[str], status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        render_oauth_error(message, sid, origins), status_code=status_code, headers=_PAGE_HEADERS
    )


@router.get("/{server_id}/callback", response_class=HTMLResponse, response_model=None)
async def oauth_mcp_callback(
    request: Request,
    server_id: UUID,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
) -> HTMLResponse | RedirectResponse:
    """Receive the Authorization Code redirect from the IdP.

    exchanges the code but stores no token. On success it
    redirects (303) to ``/api/oauth/mcp/{server_id}/done#collhive_claim=<handle>``
    — the one-time claim handle in the fragment, so it never reaches a
    server log — or, when the pending row has a mobile_return_url registered
    (native auth sheet flow), 302s to that URL with ``?status=ready`` and the
    handle in the fragment. The app that started the consent then claims it
    with ``POST /api/oauth/consents/claim``. A failure renders an error page
    (or redirects the mobile return URL with ``?status=error``).
    """
    sid = str(server_id)

    if error:
        detail = error_description or error
        logger.warning("OAuth callback error for server %s: %s", server_id, detail)
        # Try to read the mobile return URL from the pending row for error branch.
        mobile_return_url: str | None = None
        if state:
            mobile_return_url = await get_mobile_return_url(state)
        if mobile_return_url:
            return _mobile_redirect(mobile_return_url, claim_handle=None)
        return _error_page(detail, sid, await _message_origins(request))

    if not code or not state:
        return _error_page(
            "Missing code or state parameter", sid, await _message_origins(request), 400
        )

    # Read mobile_return_url before the exchange (the row is consumed at claim).
    mobile_return_url = await get_mobile_return_url(state)

    try:
        handle = await complete_consent_flow(server_id, code, state)
        logger.info("OAuth consent exchange completed for server %s; awaiting claim", server_id)
        if mobile_return_url:
            return _mobile_redirect(mobile_return_url, claim_handle=handle)
        return RedirectResponse(
            url=f"/api/oauth/mcp/{sid}/done#{OAUTH_CLAIM_PARAM}={handle}",
            status_code=status.HTTP_303_SEE_OTHER,
            headers=_PAGE_HEADERS,
        )
    except TokenExchangeFailed as exc:
        # Already logged by complete_consent (server id, HTTP
        # status, IdP error code); the detail may quote the IdP's
        # error_description, so it is shown, not logged again.
        if mobile_return_url:
            return _mobile_redirect(mobile_return_url, claim_handle=None)
        return _error_page(str(exc.detail), sid, await _message_origins(request))
    except HTTPException as exc:
        logger.warning("OAuth consent failed for server %s: %s", server_id, exc.detail)
        if mobile_return_url:
            return _mobile_redirect(mobile_return_url, claim_handle=None)
        return _error_page(str(exc.detail), sid, await _message_origins(request))
    except Exception:
        logger.warning("OAuth consent failed for server %s", server_id, exc_info=True)
        if mobile_return_url:
            return _mobile_redirect(mobile_return_url, claim_handle=None)
        return _error_page(
            "An unexpected error occurred completing the connection. "
            "Please try again or contact your administrator.",
            sid,
            await _message_origins(request),
        )


@router.get("/{server_id}/done", response_class=HTMLResponse)
async def oauth_mcp_done(request: Request, server_id: UUID) -> HTMLResponse:
    """The page a successful callback redirects to.

    Holds no secret — the claim handle is in the URL fragment. A popup posts
    ``{type: "collhive-oauth-callback", success, server_id, claim_handle}`` to
    its opener, once per CollHive origin (never ``*``), and closes; the desktop
    app reads the fragment from its own window.
    """
    return HTMLResponse(
        render_oauth_done(str(server_id), await _message_origins(request)),
        headers=_PAGE_HEADERS,
    )


def _mobile_redirect(
    return_url: str, *, claim_handle: str | None
) -> RedirectResponse | HTMLResponse:
    """Build a 302 RedirectResponse to the mobile deep-link return URL.

    Success (a *claim_handle*): ``?status=ready`` and the handle in the
    fragment — deliberately not the earlier ``status=ok``, so
    an app too old to claim reads it as a failed connection instead of
    retrying into the same consent again. Failure: ``?status=error``.

    Defense-in-depth: re-validates the scheme allowlist before redirecting.
    Falls back to a plain HTML error page if the stored URL is somehow invalid.
    """
    try:
        validate_return_url_scheme(return_url)
    except HTTPException:
        logger.error(
            "Stored mobile_return_url %r failed scheme re-validation; falling back to HTML",
            return_url,
        )
        return HTMLResponse(
            render_oauth_error("Mobile return URL failed security check."),
            status_code=500,
            headers=_PAGE_HEADERS,
        )
    base = return_url.split("#", 1)[0]
    separator = "&" if "?" in base else "?"
    if claim_handle is None:
        return RedirectResponse(url=f"{base}{separator}status=error", status_code=302)
    return RedirectResponse(
        url=f"{base}{separator}status=ready#{OAUTH_CLAIM_PARAM}={claim_handle}",
        status_code=302,
        headers=_PAGE_HEADERS,
    )


@pending_router.post(
    "/consents/claim",
    response_model=OAuthConsentClaimResponse,
    responses={400: {"model": OAuthConsentClaimRefusedResponse}},
)
async def claim_oauth_consent(
    body: OAuthConsentClaimRequest,
    current_user: Annotated[Actor, Depends(get_current_user)],
) -> OAuthConsentClaimResponse:
    """Claim a completed MCP OAuth consent.

    The app that started the consent calls this with the one-time handle its
    consent window received. The token is stored as the caller's own
    credential only when the caller is the user who started the consent;
    the handle is then spent. Every refusal — unknown, already used,
    expired, or started by another account — is the same 400
    (``detail.code`` ``consent_claim_invalid``).
    """
    try:
        claimed = await claim_consent_result(body.handle, current_user.id)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.http_detail) from exc
    logger.info(
        "OAuth consent claimed by user %s for server %s", current_user.id, claimed.mcp_server_id
    )
    return OAuthConsentClaimResponse(
        mcp_server_id=claimed.mcp_server_id,
        mcp_server_display_name=claimed.mcp_server_display_name,
    )


@router.post("/{server_id}/declined", status_code=status.HTTP_204_NO_CONTENT)
async def report_oauth_declined(
    server_id: UUID,
    current_user: Annotated[Actor, Depends(get_current_user)],
) -> None:
    """Record that the employee dismissed the OAuth consent popup without completing it."""
    try:
        await record_consent_declined(server_id, current_user.id)
    except NotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found"
        ) from exc
    logger.info("OAuth consent declined by user %s for server %s", current_user.id, server_id)
