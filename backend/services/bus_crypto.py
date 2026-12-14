"""Encryption of what travels on the bus.

The bus never carries plaintext: every payload is sealed with a key derived for the
conversation's OWNER from the same master the stored messages use
(``derive_user_bus_key``: HKDF-SHA256 of ``MESSAGE_ENCRYPTION_KEY`` salted with
the user id, with an ``info`` of its own so the two keys differ), so rotating
that master invalidates in-flight payloads exactly as it does stored ones.
The cipher is AES-256-GCM in this process rather than
pgcrypto: a live frame is sealed and opened on every process that follows the
conversation, and a database round trip per frame per process would put the
database on the streaming path. ``aad`` (the whole envelope header: version, channel, owner, stream,
sequence, kind, exclude token) is authenticated but not secret: a payload
replayed at another position, or on another channel, or with its header altered,
fails to open.
"""

from __future__ import annotations

import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from backend.services._conversations_crypto import derive_user_bus_key

_NONCE_BYTES = 12


class BusDecryptError(Exception):
    """A bus payload could not be opened (wrong key, tampered, wrong position)."""


def seal(user_id: UUID, plaintext: bytes, aad: bytes) -> bytes:
    """``nonce || ciphertext+tag`` of *plaintext* under *user_id*'s key."""
    nonce = os.urandom(_NONCE_BYTES)
    key = derive_user_bus_key(user_id)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def open_sealed(user_id: UUID, sealed: bytes, aad: bytes) -> bytes:
    """The plaintext of ``seal``'s output; raises ``BusDecryptError``."""
    if len(sealed) <= _NONCE_BYTES:
        raise BusDecryptError("payload too short")
    key = derive_user_bus_key(user_id)
    try:
        return AESGCM(key).decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], aad)
    except InvalidTag:
        raise BusDecryptError("payload does not open") from None
