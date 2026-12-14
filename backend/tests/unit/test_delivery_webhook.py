"""Unit tests for the outbound delivery webhook SSRF guard + signed sender
(backend/automations/delivery_webhook.py).

Two groups:
  1. ``validate_delivery_url`` — the SSRF guard. DNS resolution is mocked
     (via a fake stand-in for the ``socket`` name as imported into
     delivery_webhook.py — patch-where-imported, per docs/claude-roles/CLAUDE-CODER.md) so
     these tests are hermetic: no real DNS, no real network, deterministic
     regardless of the sandbox's network access.
  2. ``send_delivery_webhook`` — the signer + sender. HTTP is mocked via
     ``httpx.MockTransport``, injected by replacing the ``httpx`` name as
     imported into delivery_webhook.py (mirrors
     backend/tests/integration/test_http_wrapper_dispatch.py's
     ``_mock_httpx`` pattern exactly). ``validate_delivery_url`` itself is
     also exercised for real in these tests (via the same fake-socket
     stand-in) rather than mocked away, so a regression in the send-time
     re-validation would be caught here too — not just in the guard's own
     tests above.

No database is needed for any test in this file.
"""

from __future__ import annotations

import hashlib
import hmac as hmac_module
import json
import socket as real_socket
import types
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import backend.automations.delivery_webhook as dw
from backend.constants import WEBHOOK_SECRET_HEADER
from backend.db.constants import WebhookAuthType

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _compute_hmac_hex(secret: str, body: bytes) -> str:
    return hmac_module.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _fake_getaddrinfo(ips: list[str], *, family=real_socket.AF_INET):
    """Build a fake ``socket.getaddrinfo`` returning *ips* for any host/port."""

    def _get(host, port, proto=None):
        return [(family, real_socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    return _get


def _patch_socket(monkeypatch, ips: list[str], *, family=real_socket.AF_INET) -> None:
    """Patch delivery_webhook.py's ``socket`` name to a stand-in whose
    ``getaddrinfo`` resolves to *ips*, without touching the real ``socket``
    module used anywhere else in the process."""
    fake = types.SimpleNamespace(
        getaddrinfo=_fake_getaddrinfo(ips, family=family),
        IPPROTO_TCP=real_socket.IPPROTO_TCP,
    )
    monkeypatch.setattr(dw, "socket", fake)


def _patch_socket_raises(monkeypatch, exc: Exception) -> None:
    def _get(host, port, proto=None):
        raise exc

    fake = types.SimpleNamespace(getaddrinfo=_get, IPPROTO_TCP=real_socket.IPPROTO_TCP)
    monkeypatch.setattr(dw, "socket", fake)


class _Captured:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []


def _handler_factory(*, status_code: int = 200, captured: _Captured | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.requests.append(request)
        return httpx.Response(status_code, json={"ok": True})

    return handler


def _mock_httpx(monkeypatch, handler) -> None:
    """Patch delivery_webhook.py's ``httpx`` name to a stand-in whose
    AsyncClient routes through httpx.MockTransport(handler) — mirrors
    test_http_wrapper_dispatch.py's ``_mock_httpx`` exactly. Keeps
    ``HTTPError`` pointed at the real class since send_delivery_webhook's
    except clause references ``httpx.HTTPError`` via this same patched name.
    """
    real_async_client = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs.pop("timeout", None)
        return real_async_client(transport=httpx.MockTransport(handler))

    fake_httpx = types.SimpleNamespace(AsyncClient=_factory, HTTPError=httpx.HTTPError)
    monkeypatch.setattr(dw, "httpx", fake_httpx)


def _handler_raises(exc: Exception):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


# ===========================================================================
# 1. validate_delivery_url — the SSRF guard
# ===========================================================================


@pytest.mark.asyncio
async def test_rejects_http_scheme(monkeypatch):
    with pytest.raises(dw.InvalidDeliveryUrlError, match="https"):
        await dw.validate_delivery_url("http://example.com/hook")


@pytest.mark.asyncio
async def test_rejects_non_https_scheme(monkeypatch):
    with pytest.raises(dw.InvalidDeliveryUrlError):
        await dw.validate_delivery_url("file:///etc/passwd")


@pytest.mark.asyncio
async def test_rejects_non_standard_port(monkeypatch):
    _patch_socket(monkeypatch, ["8.8.8.8"])
    with pytest.raises(dw.InvalidDeliveryUrlError, match="port"):
        await dw.validate_delivery_url("https://example.com:8443/hook")


@pytest.mark.asyncio
async def test_rejects_localhost(monkeypatch):
    _patch_socket(monkeypatch, ["127.0.0.1"])
    with pytest.raises(dw.InvalidDeliveryUrlError, match="disallowed"):
        await dw.validate_delivery_url("https://localhost/hook")


@pytest.mark.asyncio
async def test_rejects_loopback_ip_literal(monkeypatch):
    _patch_socket(monkeypatch, ["127.0.0.1"])
    with pytest.raises(dw.InvalidDeliveryUrlError, match="disallowed"):
        await dw.validate_delivery_url("https://127.0.0.1/hook")


@pytest.mark.asyncio
async def test_rejects_cloud_metadata_address(monkeypatch):
    _patch_socket(monkeypatch, ["169.254.169.254"])
    with pytest.raises(dw.InvalidDeliveryUrlError, match="disallowed"):
        await dw.validate_delivery_url("https://169.254.169.254/latest/meta-data/")


@pytest.mark.asyncio
async def test_rejects_private_rfc1918_ip(monkeypatch):
    _patch_socket(monkeypatch, ["10.0.0.1"])
    with pytest.raises(dw.InvalidDeliveryUrlError, match="disallowed"):
        await dw.validate_delivery_url("https://10.0.0.1/hook")


@pytest.mark.asyncio
async def test_rejects_hostname_resolving_to_private_ip(monkeypatch):
    """A hostname (not an IP literal) that resolves to an internal address
    must be rejected exactly like a bare IP literal — the guard checks
    resolved addresses, not the literal string in the URL."""
    _patch_socket(monkeypatch, ["192.168.1.50"])
    with pytest.raises(dw.InvalidDeliveryUrlError, match="disallowed"):
        await dw.validate_delivery_url("https://internal.example.com/hook")


@pytest.mark.asyncio
async def test_rejects_unique_local_ipv6(monkeypatch):
    _patch_socket(monkeypatch, ["fc00::1"], family=real_socket.AF_INET6)
    with pytest.raises(dw.InvalidDeliveryUrlError, match="disallowed"):
        await dw.validate_delivery_url("https://internal-v6.example.com/hook")


@pytest.mark.asyncio
async def test_rejects_ipv4_mapped_ipv6_loopback(monkeypatch):
    _patch_socket(monkeypatch, ["::ffff:127.0.0.1"], family=real_socket.AF_INET6)
    with pytest.raises(dw.InvalidDeliveryUrlError, match="disallowed"):
        await dw.validate_delivery_url("https://sneaky.example.com/hook")


@pytest.mark.asyncio
async def test_rejects_multicast(monkeypatch):
    _patch_socket(monkeypatch, ["224.0.0.1"])
    with pytest.raises(dw.InvalidDeliveryUrlError, match="disallowed"):
        await dw.validate_delivery_url("https://multicast.example.com/hook")


@pytest.mark.asyncio
async def test_rejects_when_any_resolved_address_is_disallowed(monkeypatch):
    """A hostname that resolves to MULTIPLE addresses is rejected if even
    ONE is disallowed — the guard does not just check the first answer."""
    _patch_socket(monkeypatch, ["8.8.8.8", "127.0.0.1"])
    with pytest.raises(dw.InvalidDeliveryUrlError, match="disallowed"):
        await dw.validate_delivery_url("https://mixed.example.com/hook")


@pytest.mark.asyncio
async def test_rejects_unresolvable_host(monkeypatch):
    _patch_socket_raises(monkeypatch, OSError("nodename nor servname provided"))
    with pytest.raises(dw.InvalidDeliveryUrlError, match="resolve"):
        await dw.validate_delivery_url("https://does-not-exist.invalid/hook")


@pytest.mark.asyncio
async def test_rejects_malformed_port(monkeypatch):
    """``urlsplit(...).port`` raises a
    bare ``ValueError`` for a non-numeric port — previously only ``OSError``
    (around the DNS resolution) was caught, so this escaped as a raw 500
    instead of a clean ``InvalidDeliveryUrlError``. No DNS resolution is
    reached, so the socket is deliberately NOT patched here."""
    with pytest.raises(dw.InvalidDeliveryUrlError, match="malformed"):
        await dw.validate_delivery_url("https://example.com:abc/hook")


@pytest.mark.asyncio
async def test_rejects_malformed_ipv6_bracket_url(monkeypatch):
    """Same malformed-URL guard: ``urlsplit()`` itself raises ``ValueError`` for an
    unterminated IPv6 literal ("Invalid IPv6 URL")."""
    with pytest.raises(dw.InvalidDeliveryUrlError, match="malformed"):
        await dw.validate_delivery_url("https://[::1/hook")


@pytest.mark.asyncio
async def test_rejects_hostname_that_fails_idna_encoding(monkeypatch):
    """Same malformed-URL guard: ``socket.getaddrinfo`` raises ``UnicodeError`` (a
    ``UnicodeEncodeError``, a ``ValueError`` subclass) — not ``OSError`` —
    when a hostname label fails IDNA encoding (e.g. an over-long label).
    Uses the REAL ``socket`` module (unpatched) since this is exactly the
    real exception type being guarded against, not a DNS-result shape the
    fake stand-in would otherwise need to fabricate."""
    long_label = "a" * 100
    with pytest.raises(dw.InvalidDeliveryUrlError, match="resolve"):
        await dw.validate_delivery_url(f"https://{long_label}.example.com/hook")


@pytest.mark.asyncio
async def test_accepts_normal_global_https_url(monkeypatch):
    """The control case: a normal public HTTPS URL on the standard port
    passes cleanly (no exception)."""
    _patch_socket(monkeypatch, ["93.184.216.34"])  # example.com-shaped public IP
    await dw.validate_delivery_url("https://example.com/hook")  # must not raise


@pytest.mark.asyncio
async def test_accepts_implicit_default_port(monkeypatch):
    """No explicit :443 in the URL — port defaults to 443, which is allowed."""
    _patch_socket(monkeypatch, ["93.184.216.34"])
    await dw.validate_delivery_url("https://example.com/webhooks/collhive")


@pytest.mark.asyncio
async def test_accepts_explicit_standard_port(monkeypatch):
    _patch_socket(monkeypatch, ["93.184.216.34"])
    await dw.validate_delivery_url("https://example.com:443/hook")


# ===========================================================================
# 2. send_delivery_webhook — signer + sender
# ===========================================================================


@pytest.mark.asyncio
async def test_token_auth_sends_secret_in_header(monkeypatch):
    _patch_socket(monkeypatch, ["93.184.216.34"])
    captured = _Captured()
    _mock_httpx(monkeypatch, _handler_factory(captured=captured))

    payload = {"automation_id": "auto-1", "run_id": "run-1", "result": "the digest"}
    await dw.send_delivery_webhook(
        target_url="https://example.com/hook",
        auth_type=WebhookAuthType.TOKEN.value,
        secret="s3cr3t-token",
        signature_header=None,
        payload=payload,
    )

    assert len(captured.requests) == 1
    req = captured.requests[0]
    assert str(req.url) == "https://example.com/hook"
    assert req.headers[WEBHOOK_SECRET_HEADER] == "s3cr3t-token"
    assert json.loads(req.content) == payload


@pytest.mark.asyncio
async def test_hmac_auth_signs_exact_posted_body(monkeypatch):
    _patch_socket(monkeypatch, ["93.184.216.34"])
    captured = _Captured()
    _mock_httpx(monkeypatch, _handler_factory(captured=captured))

    secret = "hmac-secret-xyz"
    payload = {"automation_id": "auto-2", "run_id": "run-2", "result": "today's summary"}
    await dw.send_delivery_webhook(
        target_url="https://example.com/hook",
        auth_type=WebhookAuthType.HMAC.value,
        secret=secret,
        signature_header="X-CollHive-Signature",
        payload=payload,
    )

    assert len(captured.requests) == 1
    req = captured.requests[0]
    assert str(req.url) == "https://example.com/hook"

    posted_body = req.content
    expected_signature = "sha256=" + _compute_hmac_hex(secret, posted_body)
    assert req.headers["X-CollHive-Signature"] == expected_signature, (
        "the signature must be computed over the EXACT posted body bytes"
    )
    # WEBHOOK_SECRET_HEADER must NOT also be sent in hmac mode.
    assert WEBHOOK_SECRET_HEADER not in req.headers


@pytest.mark.asyncio
async def test_hmac_missing_signature_header_refuses_to_send_unsigned(monkeypatch):
    _patch_socket(monkeypatch, ["93.184.216.34"])
    captured = _Captured()
    _mock_httpx(monkeypatch, _handler_factory(captured=captured))

    with pytest.raises(dw.DeliveryWebhookError):
        await dw.send_delivery_webhook(
            target_url="https://example.com/hook",
            auth_type=WebhookAuthType.HMAC.value,
            secret="secret",
            signature_header=None,
            payload={"result": "x"},
        )
    assert len(captured.requests) == 0, "must not send an unsigned hmac request"


@pytest.mark.asyncio
async def test_send_reraises_ssrf_rejection_as_delivery_webhook_error(monkeypatch):
    """Send-time re-validation reject (e.g. DNS now resolves to a private
    address) surfaces as DeliveryWebhookError, not InvalidDeliveryUrlError —
    the runner only needs to catch one exception type."""
    _patch_socket(monkeypatch, ["10.0.0.5"])
    with pytest.raises(dw.DeliveryWebhookError):
        await dw.send_delivery_webhook(
            target_url="https://rebound.example.com/hook",
            auth_type=WebhookAuthType.TOKEN.value,
            secret="secret",
            signature_header=None,
            payload={"result": "x"},
        )


@pytest.mark.asyncio
async def test_send_reraises_non_2xx_response_as_delivery_webhook_error(monkeypatch):
    _patch_socket(monkeypatch, ["93.184.216.34"])
    _mock_httpx(monkeypatch, _handler_factory(status_code=500))

    with pytest.raises(dw.DeliveryWebhookError):
        await dw.send_delivery_webhook(
            target_url="https://example.com/hook",
            auth_type=WebhookAuthType.TOKEN.value,
            secret="secret",
            signature_header=None,
            payload={"result": "x"},
        )


@pytest.mark.asyncio
async def test_send_reraises_network_error_as_delivery_webhook_error(monkeypatch):
    _patch_socket(monkeypatch, ["93.184.216.34"])
    _mock_httpx(monkeypatch, _handler_raises(httpx.ConnectError("connection refused")))

    with pytest.raises(dw.DeliveryWebhookError):
        await dw.send_delivery_webhook(
            target_url="https://example.com/hook",
            auth_type=WebhookAuthType.TOKEN.value,
            secret="secret",
            signature_header=None,
            payload={"result": "x"},
        )


@pytest.mark.asyncio
async def test_send_no_redirects_followed(monkeypatch):
    """send_delivery_webhook must not pass follow_redirects=True. httpx's
    raise_for_status() treats an un-followed 3xx as an error (surfaced here
    as DeliveryWebhookError) — the important assertion is that the mocked
    transport only ever saw ONE request: no automatic redirect chase to
    ``Location`` (which would have reintroduced the exact SSRF this module
    guards against — the whole point of not setting follow_redirects=True)."""
    _patch_socket(monkeypatch, ["93.184.216.34"])
    captured = _Captured()

    def handler(request: httpx.Request) -> httpx.Response:
        captured.requests.append(request)
        return httpx.Response(302, headers={"Location": "https://internal.example/hook"})

    _mock_httpx(monkeypatch, handler)

    with pytest.raises(dw.DeliveryWebhookError):
        await dw.send_delivery_webhook(
            target_url="https://example.com/hook",
            auth_type=WebhookAuthType.TOKEN.value,
            secret="secret",
            signature_header=None,
            payload={"result": "x"},
        )
    assert len(captured.requests) == 1, "a redirect must not be automatically followed"


@pytest.mark.asyncio
async def test_decrypt_delivery_secret_calls_pgp_sym_decrypt():
    """decrypt_delivery_secret issues the expected pgcrypto SELECT — verified
    against a stand-in AsyncSession (no real DB needed for this shape check;
    the real round-trip is covered by the integration mint test)."""
    db = AsyncMock()
    scalar_result = MagicMock()
    scalar_result.scalar_one.return_value = "plaintext-secret"
    db.execute = AsyncMock(return_value=scalar_result)

    result = await dw.decrypt_delivery_secret(db, b"ciphertext-bytes")

    assert result == "plaintext-secret"
    args, kwargs = db.execute.call_args
    assert "pgp_sym_decrypt" in str(args[0])
    # Assert the ciphertext is bound, NOT the parameter's name. The service-layer migration
    # routed this through backend/services/credential_crypto.py::decrypt_value,
    # which binds it as `ciphertext` rather than `enc` — same SQL, same input,
    # same result. Pinning the bind name coupled this test to how the query was
    # built rather than what it does, which docs/claude-roles/CLAUDE-CODER.md's testing rule warns
    # against.
    assert b"ciphertext-bytes" in args[1].values()
