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
async def test_a_send_posts_the_encrypted_body_with_the_headers_a_push_service_needs():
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
