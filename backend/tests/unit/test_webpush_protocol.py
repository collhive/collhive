"""Web Push on ``cryptography``: the RFC 8291 test vector, an independent decrypt, the VAPID token
and the endpoints a send is refused for. Hermetic - no database, no network."""

from __future__ import annotations

import json
import struct

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from backend.services import webpush
from backend.services.webpush import b64url_decode as d
from backend.services.webpush import b64url_encode as e

# RFC 8291 section 5 and appendix A.
UA_PUBLIC = (
    "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
)
AS_PRIVATE = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"
AUTH_SECRET = "BTBZMqHH6r4Tts7J_aSIgg"
SALT = "DGv6ra1nlYgDCS1FRnbzlw"
RFC_BODY = (
    "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6Tlz"
    "AC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
)


def _device():
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(
        webpush.serialization.Encoding.X962, webpush.serialization.PublicFormat.UncompressedPoint
    )
    return private, public, b"0123456789abcdef"


def _decrypt(body: bytes, private, public: bytes, auth: bytes) -> bytes:
    """The receiving side of RFC 8291, written apart from ``encrypt_payload``."""
    salt, record_size, id_length = body[:16], struct.unpack(">I", body[16:20])[0], body[20]
    sender = body[21 : 21 + id_length]
    ciphertext = body[21 + id_length :]
    assert record_size == 4096
    shared = private.exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender)
    )
    ikm = HKDF(hashes.SHA256(), 32, auth, b"WebPush: info\x00" + public + sender).derive(shared)
    key = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\x00").derive(ikm)
    plain = AESGCM(key).decrypt(nonce, ciphertext, None)
    assert plain.endswith(b"\x02")
    return plain[:-1]


def test_the_rfc_8291_test_vector_is_reproduced_byte_for_byte():
    sender = ec.derive_private_key(int.from_bytes(d(AS_PRIVATE), "big"), ec.SECP256R1())
    body = webpush.encrypt_payload(
        b"When I grow up, I want to be a watermelon",
        UA_PUBLIC,
        AUTH_SECRET,
        _salt=d(SALT),
        _sender_private=sender,
    )
    assert e(body) == RFC_BODY


def test_a_payload_round_trips_and_every_push_is_encrypted_afresh():
    private, public, auth = _device()
    text = json.dumps({"title": "Sales: your answer is ready", "body": "Q3 forecast"}).encode()
    first = webpush.encrypt_payload(text, e(public), e(auth))
    second = webpush.encrypt_payload(text, e(public), e(auth))
    assert first != second
    assert text not in first
    assert _decrypt(first, private, public, auth) == text
    assert _decrypt(second, private, public, auth) == text


@pytest.mark.parametrize(
    ("p256dh", "auth", "size"),
    [("AAAA", e(b"0123456789abcdef"), 10), (UA_PUBLIC, "AAAA", 10), (UA_PUBLIC, AUTH_SECRET, 4000)],
)
def test_malformed_keys_and_an_oversized_payload_are_refused(p256dh, auth, size):
    with pytest.raises(ValueError):
        webpush.encrypt_payload(b"x" * size, p256dh, auth)


def test_the_vapid_token_names_the_push_service_and_verifies_with_the_public_key():
    public, private = webpush.generate_vapid_keypair()
    assert len(d(public)) == 65 and len(d(private)) == 32
    header = webpush.vapid_authorization(
        "https://fcm.googleapis.com/fcm/send/abc",
        subject="https://chat.example.com",
        public_key=public,
        private_key=private,
        now=1_000_000,
    )
    scheme, rest = header.split(" ", 1)
    assert scheme == "vapid"
    fields = dict(part.strip().split("=", 1) for part in rest.split(", "))
    assert fields["k"] == public
    head, claims, signature = fields["t"].split(".")
    assert json.loads(d(head)) == {"typ": "JWT", "alg": "ES256"}
    assert json.loads(d(claims)) == {
        "aud": "https://fcm.googleapis.com",
        "exp": 1_000_000 + 12 * 3600,
        "sub": "https://chat.example.com",
    }
    raw = d(signature)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), d(public))
    key.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))  # raises if wrong


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/fcm/send/abc",
        "https://localhost/push",
        "https://127.0.0.1/push",
        "https://10.0.0.5/push",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/push",
        "https://intranet/push",
        "https://printer.local/push",
        "https://user:pass@fcm.googleapis.com/x",
        "ftp://fcm.googleapis.com/x",
        "https:///nohost",
        "",
        "https://fcm.googleapis.com/" + "a" * 3000,
        # Numeric hosts in the short, hex, octal and decimal forms some resolvers accept.
        "https://127.1/push",
        "https://0x7f.0.0.1/push",
        "https://0177.0.0.1/push",
        "https://10.1/push",
        "https://192.168.1/push",
        "https://2130706433/push",
        "https://0x7f000001/push",
        # Any port but the https one.
        "https://fcm.googleapis.com:8443/fcm/send/abc",
        "https://fcm.googleapis.com:22/x",
        "https://fcm.googleapis.com:0/x",
        # An address that is only a wrapper of an inward IPv4 one (mapped, NAT64).
        "https://[::ffff:127.0.0.1]/push",
        "https://[64:ff9b::7f00:1]/push",
        "https://[64:ff9b::a00:1]/push",
    ],
)
def test_an_endpoint_that_is_not_a_public_https_url_is_refused(endpoint):
    with pytest.raises(webpush.PushEndpointError):
        webpush.validate_endpoint(endpoint)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://fcm.googleapis.com/fcm/send/abc",
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://web.push.apple.com/abc",
        "https://wns2-par02p.notify.windows.com/w/?token=abc",
    ],
)
def test_the_real_push_services_are_accepted(endpoint):
    webpush.validate_endpoint(endpoint)


def test_local_endpoints_need_a_development_install_and_the_switch(monkeypatch):
    webpush.validate_endpoint("http://127.0.0.1:9999/push", allow_local=True)
    monkeypatch.delenv("PUSH_ALLOW_LOCAL_ENDPOINTS", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    assert webpush.allow_local_endpoints() is False
    monkeypatch.setenv("PUSH_ALLOW_LOCAL_ENDPOINTS", "true")
    assert webpush.allow_local_endpoints() is True
    monkeypatch.setenv("ENVIRONMENT", "test")
    assert webpush.allow_local_endpoints() is True
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert webpush.allow_local_endpoints() is False


@pytest.mark.asyncio
async def test_a_send_posts_the_encrypted_body_with_the_headers_a_push_service_needs(
    monkeypatch,
):
    async def resolve(host):
        return ["142.250.1.95"]

    monkeypatch.setattr(webpush, "resolve_public_addresses", resolve)
    private, public, auth = _device()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201)

    vapid_public, vapid_private = webpush.generate_vapid_keypair()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status = await webpush.send(
            client,
            endpoint="https://fcm.googleapis.com/fcm/send/abc",
            p256dh=e(public),
            auth=e(auth),
            payload=b'{"title":"t"}',
            vapid=webpush.VapidIdentity("https://chat.example.com", vapid_public, vapid_private),
            ttl_seconds=300,
            timeout=5,
        )
    assert status == 201
    (request,) = seen
    assert request.headers["TTL"] == "300"
    assert request.headers["Content-Encoding"] == "aes128gcm"
    assert request.headers["Authorization"].startswith("vapid t=")
    assert _decrypt(request.content, private, public, auth) == b'{"title":"t"}'


# --- the guard at send time, the pinned address and the overall deadline -------------------------


def _vapid():
    public, private = webpush.generate_vapid_keypair()
    return webpush.VapidIdentity("https://chat.example.com", public, private)


async def _send(client, endpoint="https://fcm.googleapis.com/fcm/send/abc", timeout=5):
    _private, public, auth = _device()
    return await webpush.send(
        client,
        endpoint=endpoint,
        p256dh=e(public),
        auth=e(auth),
        payload=b"{}",
        vapid=_vapid(),
        ttl_seconds=300,
        timeout=timeout,
    )


@pytest.mark.asyncio
async def test_the_send_connects_to_the_checked_address_and_keeps_the_name(monkeypatch):
    async def resolve(host):
        assert host == "fcm.googleapis.com"
        return ["142.250.1.95"]

    monkeypatch.setattr(webpush, "resolve_public_addresses", resolve)
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(201)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await _send(client) == 201
    (request,) = seen
    assert request.url.host == "142.250.1.95"
    assert request.url.path == "/fcm/send/abc"
    assert request.headers["Host"] == "fcm.googleapis.com"
    assert request.extensions["sni_hostname"] == "fcm.googleapis.com"
    # The VAPID audience is still the push service's own origin.
    assert "vapid t=" in request.headers["Authorization"]


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.8", "169.254.169.254", "::1", "fd00::1"])
async def test_a_name_that_resolves_to_a_private_address_is_refused_before_any_request(
    monkeypatch, address
):
    """``127.0.0.1.nip.io`` style names pass the syntactic check; the answer is checked too."""

    async def fake_getaddrinfo(self, host, port, **kw):
        family = 10 if ":" in address else 2
        return [(family, 1, 6, "", (address, port))]

    monkeypatch.setattr("asyncio.BaseEventLoop.getaddrinfo", fake_getaddrinfo)
    called: list[httpx.Request] = []

    def handler(request):
        called.append(request)
        return httpx.Response(201)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(webpush.PushEndpointError):
            await _send(client, "https://127.0.0.1.nip.io/push")
    assert called == []


@pytest.mark.asyncio
async def test_one_private_answer_among_public_ones_refuses_the_name(monkeypatch):
    async def fake_getaddrinfo(self, host, port, **kw):
        return [(2, 1, 6, "", ("93.184.216.34", port)), (2, 1, 6, "", ("10.0.0.8", port))]

    monkeypatch.setattr("asyncio.BaseEventLoop.getaddrinfo", fake_getaddrinfo)
    with pytest.raises(webpush.PushEndpointError):
        await webpush.resolve_public_addresses("push.example.com")


@pytest.mark.asyncio
async def test_the_guard_runs_at_send_time_too(monkeypatch):
    """A stored endpoint that would no longer be accepted is not sent to."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(201))
    ) as client:
        for endpoint in ("https://127.1/push", "http://fcm.googleapis.com/x", "https://x.io:8443/"):
            with pytest.raises(webpush.PushEndpointError):
                await _send(client, endpoint)


@pytest.mark.asyncio
async def test_a_server_that_drips_forever_is_cut_off_at_the_deadline(monkeypatch):
    """httpx's timeout is per phase; a byte every 0.2 s never trips a 1 s read timeout, so the
    whole send is bounded by its own deadline."""
    import asyncio
    import time

    monkeypatch.setattr(webpush, "allow_local_endpoints", lambda: True)

    async def drip(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
        try:
            while True:
                writer.write(b"x")
                await writer.drain()
                await asyncio.sleep(0.2)
        except (ConnectionError, asyncio.CancelledError):
            pass

    server = await asyncio.start_server(drip, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    started = time.monotonic()
    try:
        async with httpx.AsyncClient() as client:
            with pytest.raises(TimeoutError):
                await _send(client, f"http://127.0.0.1:{port}/push", timeout=1.0)
    finally:
        server.close()
    assert time.monotonic() - started < 2.5


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "::ffff:10.0.0.1"])
async def test_a_wrapped_inward_answer_is_refused(monkeypatch, address):
    async def fake_getaddrinfo(self, host, port, **kw):
        return [(10, 1, 6, "", (address, port, 0, 0))]

    monkeypatch.setattr("asyncio.BaseEventLoop.getaddrinfo", fake_getaddrinfo)
    with pytest.raises(webpush.PushEndpointError):
        await webpush.resolve_public_addresses("push.example.com")


@pytest.mark.asyncio
async def test_a_wrapped_public_answer_is_accepted(monkeypatch):
    async def fake_getaddrinfo(self, host, port, **kw):
        return [(10, 1, 6, "", ("64:ff9b::808:808", port, 0, 0))]

    monkeypatch.setattr("asyncio.BaseEventLoop.getaddrinfo", fake_getaddrinfo)
    assert await webpush.resolve_public_addresses("push.example.com") == ["64:ff9b::808:808"]


@pytest.mark.asyncio
async def test_the_next_address_is_tried_when_the_first_refuses_the_connection(monkeypatch):
    async def resolve(host):
        return ["2a00:1450::1", "142.250.1.95"]

    monkeypatch.setattr(webpush, "resolve_public_addresses", resolve)
    tried: list[str] = []

    def handler(request):
        tried.append(request.url.host)
        if request.url.host == "2a00:1450::1":
            raise httpx.ConnectError("network unreachable")
        return httpx.Response(201)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await _send(client) == 201
    assert tried == ["2a00:1450::1", "142.250.1.95"]


@pytest.mark.asyncio
async def test_every_address_refusing_raises_the_last_connect_error(monkeypatch):
    async def resolve(host):
        return ["2a00:1450::1", "142.250.1.95"]

    monkeypatch.setattr(webpush, "resolve_public_addresses", resolve)

    def handler(request):
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.ConnectError):
            await _send(client)
