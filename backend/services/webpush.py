"""Web Push protocol, with no database and no CollHive types: VAPID signing and payload encryption.

One module for the two standards a notification to a browser needs, written on ``cryptography``
(already a dependency) rather than a library, so a send is one async ``httpx`` request and the
whole thing is checkable against the RFC's own test vector (``test_webpush_protocol.py``):

* RFC 8291 (message encryption, ``aes128gcm``): the payload is encrypted to the device's
  ``p256dh`` public key and ``auth`` secret, so the push service only ever carries ciphertext.
* RFC 8292 (VAPID): the install proves who sends with a short-lived ES256 token over the push
  service's origin, ``Authorization: vapid t=<token>, k=<public key>``.

Nothing here logs: callers get a status code or an exception whose text carries no endpoint, key
or payload.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import ipaddress
import json
import logging
import os
import re
import socket
import struct
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from backend.constants import (
    PUSH_ENDPOINT_MAX_CHARS,
    PUSH_VAPID_TOKEN_SECONDS,
    SANDBOX_RUNNER_DEV_ENVIRONMENTS,
)

# RFC 8188 record size: one record holds the whole payload (the push services cap a payload at
# 4096 bytes, and a notification here is a few hundred).
_RECORD_SIZE = 4096
# The most plaintext one record holds: the header (21 + 65), the GCM tag (16) and the delimiter (1).
_PAYLOAD_MAX_BYTES = _RECORD_SIZE - 86 - 16 - 1
_LAST_RECORD_DELIMITER = b"\x02"
_UNCOMPRESSED_POINT_LENGTH = 65
_AUTH_SECRET_LENGTH = 16

#: A last host label that is a number in decimal, hex or octal form (no top-level domain is).
_NUMERIC_LABEL = re.compile(r"^(0x[0-9a-f]*|[0-9]+)$")

#: Host suffixes that are never a public push service.
_INTERNAL_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".intranet")


# ``httpx`` logs "HTTP Request: POST <url>" at INFO (and ``httpcore`` the host at DEBUG), and a push
# endpoint is a secret capability URL: no log line may carry it. While a send is in flight in this
# task, those two loggers drop their records (everything else they log is untouched).
_SENDING: contextvars.ContextVar[bool] = contextvars.ContextVar("webpush_sending", default=False)


class _DropWhileSending(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _SENDING.get()


for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).addFilter(_DropWhileSending())


class PushEndpointError(ValueError):
    """The endpoint is not one CollHive will send to (the message never carries it)."""


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def validate_endpoint(endpoint: str, *, allow_local: bool = False) -> None:
    """Refuse an endpoint that is not a public https URL: the server POSTs to it, so an employee
    must not be able to aim it at an internal service. ``allow_local`` (development only) accepts
    any http(s) host, for a local stub push service."""
    if not endpoint or len(endpoint) > PUSH_ENDPOINT_MAX_CHARS:
        raise PushEndpointError("The push endpoint is empty or too long.")
    try:
        parts = urlsplit(endpoint)
        host = parts.hostname
        parts.port  # noqa: B018 - raises on a malformed port
    except ValueError as exc:
        raise PushEndpointError("The push endpoint is not a valid URL.") from exc
    if parts.username or parts.password or parts.fragment:
        raise PushEndpointError("The push endpoint carries credentials or a fragment.")
    if not host:
        raise PushEndpointError("The push endpoint has no host.")
    if allow_local:
        if parts.scheme not in ("http", "https"):
            raise PushEndpointError("The push endpoint must be an http(s) URL.")
        return
    if parts.scheme != "https":
        raise PushEndpointError("The push endpoint must be an https URL.")
    if parts.port not in (None, 443):
        raise PushEndpointError("The push endpoint must use the https port.")
    host = host.lower().rstrip(".")
    if "." not in host or host == "localhost" or host.endswith(_INTERNAL_SUFFIXES):
        raise PushEndpointError("The push endpoint is not a public host.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Not a canonical address. A name whose last label looks like a number ("127.1",
        # "0x7f.0.0.1", "0177.0.0.1", "2130706433") is an address in the short, hex or octal
        # forms some resolvers accept: never a public push service.
        if _NUMERIC_LABEL.match(host.rsplit(".", 1)[-1]):
            raise PushEndpointError("The push endpoint is not a public host.") from None
        return
    if not _is_public(address):
        raise PushEndpointError("The push endpoint is not a public address.")


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether the address is global, after unwrapping an embedded IPv4 one: an IPv4-mapped
    ``::ffff:a.b.c.d`` or a NAT64 ``64:ff9b::a.b.c.d`` reaches that IPv4 host, so it is judged
    as that host is."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped.is_global
        if address in _NAT64:
            return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF).is_global
    return address.is_global


def allow_local_endpoints() -> bool:
    """True only on a development install that set ``PUSH_ALLOW_LOCAL_ENDPOINTS=true``."""
    from backend.constants import (
        DEFAULT_PUSH_ALLOW_LOCAL_ENDPOINTS,
        ENV_ENVIRONMENT,
        ENV_PUSH_ALLOW_LOCAL_ENDPOINTS,
        env_bool,
        env_str,
    )

    environment = (env_str(ENV_ENVIRONMENT, "") or "").strip().lower()
    if environment not in SANDBOX_RUNNER_DEV_ENVIRONMENTS:
        return False
    return env_bool(ENV_PUSH_ALLOW_LOCAL_ENDPOINTS, DEFAULT_PUSH_ALLOW_LOCAL_ENDPOINTS)


def generate_vapid_keypair() -> tuple[str, str]:
    """A fresh P-256 pair as ``(public key, private key)``: the public one is the uncompressed
    point, the private one the raw 32-byte scalar, both base64url (the formats browsers and the
    push services use)."""
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    scalar = key.private_numbers().private_value.to_bytes(32, "big")
    return b64url_encode(public), b64url_encode(scalar)


def _private_key_from_scalar(scalar_b64: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(b64url_decode(scalar_b64), "big"), ec.SECP256R1())


def vapid_authorization(
    endpoint: str, *, subject: str, public_key: str, private_key: str, now: float | None = None
) -> str:
    """The ``Authorization`` header value for a send to *endpoint*: an ES256 JWT whose audience is
    the push service's origin."""
    parts = urlsplit(endpoint)
    audience = f"{parts.scheme}://{parts.netloc}"
    issued = int(now if now is not None else time.time())
    header = b64url_encode(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = b64url_encode(
        json.dumps(
            {"aud": audience, "exp": issued + PUSH_VAPID_TOKEN_SECONDS, "sub": subject}
        ).encode()
    )
    signing_input = f"{header}.{claims}".encode("ascii")
    der = _private_key_from_scalar(private_key).sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    signature = b64url_encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={header}.{claims}.{signature}, k={public_key}"


def encrypt_payload(
    plaintext: bytes,
    p256dh: str,
    auth: str,
    *,
    _salt: bytes | None = None,
    _sender_private: ec.EllipticCurvePrivateKey | None = None,
) -> bytes:
    """The request body of a push: *plaintext* encrypted to the device (RFC 8291, ``aes128gcm``,
    one record). ``p256dh`` and ``auth`` are the base64url values of the browser's subscription.
    The ``_``-prefixed arguments pin the random parts for the RFC's test vector."""
    if len(plaintext) > _PAYLOAD_MAX_BYTES:
        raise ValueError("The push payload is too large.")
    receiver_public_bytes = b64url_decode(p256dh)
    auth_secret = b64url_decode(auth)
    if (
        len(receiver_public_bytes) != _UNCOMPRESSED_POINT_LENGTH
        or len(auth_secret) != _AUTH_SECRET_LENGTH
    ):
        raise ValueError("The push subscription keys are malformed.")
    receiver_public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), receiver_public_bytes
    )
    sender_private = _sender_private or ec.generate_private_key(ec.SECP256R1())
    sender_public_bytes = sender_private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    shared_secret = sender_private.exchange(ec.ECDH(), receiver_public)
    key_info = b"WebPush: info\x00" + receiver_public_bytes + sender_public_bytes
    input_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=auth_secret, info=key_info).derive(
        shared_secret
    )
    salt = _salt if _salt is not None else os.urandom(16)
    content_key = HKDF(
        algorithm=hashes.SHA256(), length=16, salt=salt, info=b"Content-Encoding: aes128gcm\x00"
    ).derive(input_key)
    nonce = HKDF(
        algorithm=hashes.SHA256(), length=12, salt=salt, info=b"Content-Encoding: nonce\x00"
    ).derive(input_key)
    ciphertext = AESGCM(content_key).encrypt(nonce, plaintext + _LAST_RECORD_DELIMITER, None)
    header = salt + struct.pack(">IB", _RECORD_SIZE, len(sender_public_bytes)) + sender_public_bytes
    return header + ciphertext


@dataclass(frozen=True)
class VapidIdentity:
    """The install's key pair and the contact URL its tokens name."""

    subject: str
    public_key: str
    private_key: str


async def resolve_public_addresses(host: str) -> list[str]:
    """The addresses *host* resolves to, every one of which must be global. Raises
    ``PushEndpointError`` when any is not (a public name pointing at a private address, like
    ``127.0.0.1.nip.io``), and ``OSError`` when the name does not resolve."""
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    addresses: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        address = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        if not _is_public(address):
            raise PushEndpointError("The push endpoint resolves to a non-public address.")
        if sockaddr[0] not in addresses:
            addresses.append(sockaddr[0])
    if not addresses:
        raise OSError("The push endpoint did not resolve.")
    return addresses


async def send(
    client: httpx.AsyncClient,
    *,
    endpoint: str,
    p256dh: str,
    auth: str,
    payload: bytes,
    vapid: VapidIdentity,
    ttl_seconds: int,
    timeout: float,
) -> int:
    """POST one encrypted notification and return the push service's status code (201 = accepted;
    404 and 410 = the subscription is gone). Raises ``httpx.HTTPError`` when the service cannot be
    reached, ``TimeoutError`` past *timeout* for the WHOLE exchange (httpx's own timeout is per
    phase, so a server dripping a byte at a time would hold the socket for minutes), and
    ``PushEndpointError`` when the endpoint fails the guard now (checked again here, not only at
    subscribe). The redirect is never followed.

    Outside development the host is resolved here, every address must be global, and the request
    goes to the checked address itself (TLS server name and ``Host`` stay the name), so a DNS answer
    that changes between the check and the connection cannot aim the send inward."""
    local = allow_local_endpoints()
    validate_endpoint(endpoint, allow_local=local)
    body = encrypt_payload(payload, p256dh, auth)
    marker = _SENDING.set(True)
    try:
        async with asyncio.timeout(timeout):
            if local:
                response = await _post(
                    client, endpoint, endpoint, body, vapid, ttl_seconds, timeout, {}, {}
                )
            else:
                parts = urlsplit(endpoint)
                host = parts.hostname or ""
                addresses = await resolve_public_addresses(host)
                # Each attempt may use only a share of the budget to connect, so one address that
                # does not answer (a host with broken IPv6) leaves time for the next.
                limits = httpx.Timeout(timeout, connect=timeout / (len(addresses) + 1))
                response = None
                for index, address in enumerate(addresses):
                    literal = f"[{address}]" if ":" in address else address
                    target = parts._replace(netloc=literal).geturl()
                    try:
                        response = await _post(
                            client,
                            endpoint,
                            target,
                            body,
                            vapid,
                            ttl_seconds,
                            limits,
                            {"Host": host},
                            {"sni_hostname": host},
                        )
                        break
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        if index == len(addresses) - 1:
                            raise
    finally:
        _SENDING.reset(marker)
    return response.status_code


async def _post(
    client: httpx.AsyncClient,
    endpoint: str,
    target: str,
    body: bytes,
    vapid: VapidIdentity,
    ttl_seconds: int,
    timeout: float | httpx.Timeout,
    extra_headers: dict[str, str],
    extensions: dict[str, str],
) -> httpx.Response:
    return await client.post(
        target,
        content=body,
        headers={
            **extra_headers,
            "Authorization": vapid_authorization(
                endpoint,
                subject=vapid.subject,
                public_key=vapid.public_key,
                private_key=vapid.private_key,
            ),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(ttl_seconds),
            "Urgency": "normal",
        },
        extensions=extensions,
        timeout=timeout,
        follow_redirects=False,
    )
