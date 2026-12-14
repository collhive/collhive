"""Outbound delivery webhook: the SSRF guard + the signed-POST sender.

This module is the security core for the OUTBOUND delivery method: CollHive
POSTs an automation run's result to a user-supplied URL. Unlike every other
outbound HTTP call in this codebase (admin-configured provider/wrapper base
URLs, OIDC discovery, etc.), the target here is picked by an ordinary user at
compose time — so it must be treated as untrusted input and defended against
Server-Side Request Forgery (SSRF): without a guard, a user could point an
automation at ``http://169.254.169.254/latest/meta-data/`` (cloud instance
metadata), ``https://localhost:5432`` (an internal service), or any other
address the CollHive backend can reach but the public internet cannot.

Consumed by:
  - ``backend/api/automations.py::create_automation`` — calls
    ``validate_delivery_url`` at COMPOSE time (before minting a secret /
    storing the row), mapping a rejection to HTTP 400.
  - ``backend/automations/runner.py::_deliver_webhook`` — calls
    ``send_delivery_webhook`` at SEND time, which re-validates internally
    (see below) before making the request.

SSRF guard design (``validate_delivery_url``)
-----------------------------------------------
1. Scheme must be exactly ``https`` — no ``http``, ``file``, ``gopher``, etc.
2. Port must be the standard HTTPS port (443, whether implicit or explicit)
   — rejects a non-standard port outright rather than trying to enumerate
   which internal services might live behind one.
3. The hostname is resolved via ``socket.getaddrinfo`` (off the event loop,
   via ``asyncio.to_thread``) and EVERY returned address is checked with the
   stdlib ``ipaddress`` module. An address is rejected unless it is a
   "global" unicast address — this is a default-deny allowlist, not a
   denylist of known-bad ranges, so it also covers ranges without a name
   (e.g. IETF Protocol Assignments) for free. Explicitly covered by the
   checks below (defense in depth — ``is_global`` alone is not enough: the
   stdlib flags some multicast ranges as "global" for historical reasons,
   see the checks below):
     - loopback            (127.0.0.0/8, ::1)
     - private / RFC1918   (10/8, 172.16/12, 192.168/16)
     - link-local           (169.254.0.0/16, incl. 169.254.169.254 — the
                             AWS/GCP/Azure cloud metadata address; also
                             fe80::/10)
     - unique-local IPv6    (fc00::/7 — the private/ULA range)
     - multicast
     - reserved / unspecified (0.0.0.0, ::, IETF reserved blocks)
   IPv4-mapped IPv6 literals (``::ffff:127.0.0.1``) are correctly caught —
   Python's ``ipaddress.ip_address`` classifies them as loopback/private via
   the same flags, verified in this module's tests.

DNS-rebinding residual (ACCEPTED, documented — do not "fix" by weakening the
guard elsewhere)
-----------------------------------------------------------------------------
``validate_delivery_url`` resolves and checks addresses at the moment it is
called; the actual TCP connection made after a successful check is a
SEPARATE DNS resolution performed by httpx/the OS resolver. A malicious
target could pass validation with a public-IP DNS answer and then flip its
DNS record to a private/loopback address before the connection is made
(classic TOCTOU DNS rebinding). Full mitigation would require resolving the
hostname ourselves, validating that specific IP, and then connecting
DIRECTLY to the validated IP (pinning) while still presenting the original
hostname for TLS SNI/certificate validation — httpx has no first-class
support for "connect to this pre-resolved IP" without a custom transport
that reimplements connection-establishment, which is a meaningfully larger
change than this change. Mitigation actually applied: ``send_delivery_webhook``
re-runs ``validate_delivery_url`` immediately before every send (in addition
to the create-time check in ``create_automation``), which shrinks the
TOCTOU window to "between validation and connect" for a SINGLE request
rather than leaving a stale validation from compose time to apply
indefinitely across every future scheduled run. The remaining window (one
DNS lookup during validation, a second DNS lookup during the actual
connection, moments later) is the accepted residual risk for this change —
flagged explicitly, not silently
shipped.

No open redirects: ``send_delivery_webhook`` does NOT pass
``follow_redirects=True`` to httpx (the default is False) — a validated
target URL that responds with a redirect to an internal address must not be
silently followed, which would otherwise reintroduce the exact SSRF this
module guards against.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import socket
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from backend.automations.webhooks import compute_hmac_hex
from backend.constants import (
    DELIVERY_WEBHOOK_TIMEOUT_SECONDS,
    WEBHOOK_SECRET_HEADER,
)
from backend.db.constants import WebhookAuthType
from backend.services.credential_crypto import decrypt_value

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_ALLOWED_SCHEME = "https"
_ALLOWED_PORT = 443


class InvalidDeliveryUrlError(ValueError):
    """Raised by ``validate_delivery_url`` when a user-supplied delivery
    target URL fails the SSRF guard — bad scheme/port, unresolvable
    hostname, or every resolved address is loopback/private/link-local/
    unique-local/multicast/reserved (including the cloud metadata address).

    A ``ValueError`` subclass so ``create_automation`` can map it straight
    to HTTP 400. ``send_delivery_webhook`` catches it internally and
    re-raises as ``DeliveryWebhookError`` (see below) — the runner never
    needs to know about this exception directly.
    """


class DeliveryWebhookError(Exception):
    """Raised when an outbound delivery webhook POST could not be sent, was
    rejected by the SSRF guard at send time, or the receiver responded with
    a non-2xx status.

    MUST always be caught by the caller (``backend/automations/runner.py``'s
    ``_deliver_webhook``) — a delivery failure is never allowed to crash an
    automation run. The run's actual result is already recorded
    unconditionally in the owner's monitoring conversation before a delivery step ever runs, so the
    owner does not lose the
    result even when the outbound POST fails.
    """


async def validate_delivery_url(url: str) -> None:
    """SSRF guard for a user-supplied outbound delivery target URL.

    Raises ``InvalidDeliveryUrlError`` (see that class's docstring) on any
    rejection; returns ``None`` silently when the URL passes. Called at
    BOTH compose time (``create_automation``) and immediately before every
    send (``send_delivery_webhook`` below) — see the module docstring's
    DNS-rebinding note for why both call sites matter.
    """
    # `urlsplit()` itself, and the lazy `.hostname`/`.port` properties it
    # returns, can raise on a MALFORMED url — not just an unwanted one:
    # `urlsplit("https://[::1/hook")` (an unterminated IPv6 literal) raises
    # `ValueError` from `urlsplit()` directly, and
    # `urlsplit("https://example.com:abc/hook").port` raises `ValueError` on
    # access (a non-numeric port). Both are caught here and rejected as the
    # same clean `InvalidDeliveryUrlError` a deliberately-bad scheme/port is
    # — previously only `OSError` was
    # caught (around the DNS resolution below), so a malformed URL escaped
    # as a raw 500 on both the compose (`create_automation`) and graph-save
    # (`_identity_and_mint_issues`) paths instead of a 422/400.
    try:
        parts = urlsplit(url)

        if parts.scheme != _ALLOWED_SCHEME:
            raise InvalidDeliveryUrlError(
                f"Delivery target URL must use https:// (got scheme {parts.scheme!r})."
            )

        hostname = parts.hostname
        if not hostname:
            raise InvalidDeliveryUrlError("Delivery target URL must include a hostname.")

        port = parts.port or _ALLOWED_PORT
        if port != _ALLOWED_PORT:
            raise InvalidDeliveryUrlError(
                f"Delivery target URL must use the standard HTTPS port {_ALLOWED_PORT} "
                f"(got port {port})."
            )
    except InvalidDeliveryUrlError:
        raise
    except (ValueError, UnicodeError) as exc:
        raise InvalidDeliveryUrlError(f"Delivery target URL is malformed: {exc}") from exc

    try:
        # `socket.getaddrinfo` also raises `UnicodeError` (a `ValueError`
        # subclass) — not just `OSError` — when the hostname fails IDNA
        # encoding (e.g. an over-long label); see the note
        # above. Caught explicitly alongside `OSError` for the same reason.
        addrinfo = await asyncio.to_thread(
            socket.getaddrinfo, hostname, port, proto=socket.IPPROTO_TCP
        )
    except (OSError, ValueError, UnicodeError) as exc:
        raise InvalidDeliveryUrlError(
            f"Could not resolve delivery target host {hostname!r}: {exc}"
        ) from exc

    if not addrinfo:
        raise InvalidDeliveryUrlError(f"Could not resolve delivery target host {hostname!r}.")

    for _family, _type, _proto, _canonname, sockaddr in addrinfo:
        raw_ip = sockaddr[0].split("%", 1)[0]  # strip an IPv6 zone id, if present
        ip = ipaddress.ip_address(raw_ip)
        # Default-deny: reject unless the address is a plain global unicast
        # address. `is_global` alone is not sufficient (some multicast
        # ranges are flagged global by the stdlib for historical reasons),
        # so the individual categories are checked explicitly too — see the
        # module docstring for the full list this covers.
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise InvalidDeliveryUrlError(
                f"Delivery target host {hostname!r} resolves to a disallowed address "
                f"({ip}) — loopback, private, link-local, multicast, and reserved "
                "addresses (including the cloud metadata address) are not permitted."
            )


async def decrypt_delivery_secret(db: AsyncSession, encrypted_secret: bytes) -> str:
    """Decrypt an outbound delivery webhook's CollHive-generated secret via
    pgcrypto (same DEK/pattern as
    ``backend/api/automation_webhooks.py::_decrypt_hmac_secret``) — the ONLY
    place in the runtime the plaintext secret is reconstituted, and only
    in-process, never logged or returned.
    """
    return await decrypt_value(db, encrypted_secret)


async def send_delivery_webhook(
    *,
    target_url: str,
    auth_type: str,
    secret: str,
    signature_header: str | None,
    payload: dict,
) -> None:
    """Sign and POST *payload* (as JSON) to *target_url*.

    Re-validates *target_url* with ``validate_delivery_url`` immediately
    before sending (see the module docstring's DNS-rebinding note) — this
    is NOT redundant with the create-time check in ``create_automation``,
    since a scheduled automation may run long after it was composed and DNS
    can change in between.

    The JSON body is serialized ONCE to bytes and that exact byte string is
    both what gets signed (hmac mode) and what gets sent — never
    re-serialized between signing and sending, so the signature always
    matches the exact posted body.

    ``auth_type == 'hmac'``  — signs the body with
        ``backend.automations.webhooks.compute_hmac_hex`` and sends the
        result as ``sha256=<hex>`` in the configured *signature_header*
        (mirrors the inbound webhook's accepted format).
    ``auth_type == 'token'`` (or anything else) — sends *secret* verbatim in
        the ``WEBHOOK_SECRET_HEADER`` header (``X-Webhook-Secret``).

    No redirects are followed (httpx's default) — see the module docstring.

    Raises ``DeliveryWebhookError`` on ANY failure (SSRF re-validation
    reject, DNS/connection error, timeout, non-2xx response). Never raises
    anything else — the caller (the runner) only needs to catch this one
    exception type.
    """
    try:
        await validate_delivery_url(target_url)
    except InvalidDeliveryUrlError as exc:
        raise DeliveryWebhookError(f"target URL failed validation at send time: {exc}") from exc

    body_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}

    if auth_type == WebhookAuthType.HMAC.value:
        if not signature_header:
            # Should be unreachable — ck_automation_delivery_webhooks_auth_shape
            # guarantees an hmac row always has a signature_header. Fail loudly
            # rather than silently sending an unsigned request.
            raise DeliveryWebhookError(
                "hmac delivery webhook is missing its signature_header — refusing to "
                "send an unsigned request."
            )
        headers[signature_header] = f"sha256={compute_hmac_hex(secret, body_bytes)}"
    else:
        headers[WEBHOOK_SECRET_HEADER] = secret

    try:
        async with httpx.AsyncClient(timeout=DELIVERY_WEBHOOK_TIMEOUT_SECONDS) as client:
            response = await client.post(target_url, content=body_bytes, headers=headers)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise DeliveryWebhookError(f"POST to delivery target URL failed: {exc}") from exc
