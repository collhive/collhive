"""Schemas for the MCP OAuth consent claim."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class OAuthConsentClaimRequest(BaseModel):
    """``POST /api/oauth/consents/claim`` — the one-time claim handle the
    consent's callback handed to the completing window (the postMessage's
    ``claim_handle``, or ``collhive_claim`` in a callback URL's fragment)."""

    handle: str = Field(min_length=1, max_length=256)


class OAuthConsentClaimResponse(BaseModel):
    """A claimed consent: the token is now stored as the caller's own
    credential for this server."""

    mcp_server_id: UUID
    mcp_server_display_name: str


class OAuthConsentClaimRefusal(BaseModel):
    """Why a claim stored nothing — the 400 body's ``detail``. One code for
    every case (unknown, already claimed, expired, started by another
    account), so a refusal reveals nothing about someone else's consent."""

    code: Literal["consent_claim_invalid"]
    message: str


class OAuthConsentClaimRefusedResponse(BaseModel):
    """The claim endpoint's 400 body."""

    detail: OAuthConsentClaimRefusal
