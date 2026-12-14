"""Per-user DEK derivation + pgcrypto-compatible encrypt/decrypt for conversation data.

Covers both text message content (``messages.content``) and binary attachment
data (``message_attachments.data``).  Both use the **same** per-user
HKDF-SHA256 DEK so the same master key and key-rotation semantics apply.

pgcrypto functions used:
  pgp_sym_encrypt(text, key)           — text in, opaque bytea out
  pgp_sym_decrypt(bytea, key)          — opaque bytea in, text out
  pgp_sym_encrypt_bytea(bytea, key)    — raw bytea in, opaque bytea out
  pgp_sym_decrypt_bytea(bytea, key)    — opaque bytea in, raw bytea out

Private db-taking helper — moved verbatim out of
``backend/conversations/crypto.py``. Deliberately imported by TWO domains —
``backend.services._conversations_persistence`` /
``_conversations_title_generator`` (the conversations domain) and
``backend.services._admin_chat_persistence`` (the admin-chat domain, a
different pair of tables):
this is one shared helper correctly reused across domains, not duplicated
logic. Key derivation is security-load-bearing and must not change: rotating
or altering it invalidates every stored message.
"""

from typing import Any
from uuid import UUID

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import DEFAULT_MESSAGE_ENCRYPTION_KEY, ENV_MESSAGE_ENCRYPTION_KEY, env_str

_HKDF_INFO = b"collhive-conversation-content"
# The live bus seals its payloads with a key of its own:
# the same master and salt, a different HKDF `info`, so the bytes that protect
# stored messages are never also the bytes of a second cipher.
_BUS_HKDF_INFO = b"collhive-bus-v1"
# The key a service's session keys are HMAC'd with: the same master, an
# `info` of its own, no per-user salt (one key for every employee, so every backend process
# computes the same key for the same inputs).
_SERVICE_SESSION_HKDF_INFO = b"collhive-service-session-v1"


def _master_key() -> bytes:
    return env_str(ENV_MESSAGE_ENCRYPTION_KEY, DEFAULT_MESSAGE_ENCRYPTION_KEY).encode()


def derive_user_dek(user_id: UUID) -> str:
    """Derive the per-user data-encryption key as a hex string suitable for pgcrypto."""
    kdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=user_id.bytes,
        info=_HKDF_INFO,
    )
    return kdf.derive(_master_key()).hex()


def derive_user_bus_key(user_id: UUID) -> bytes:
    """The per-user key the bus seals payloads with (AES-256-GCM, 32 bytes)."""
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=user_id.bytes, info=_BUS_HKDF_INFO
    ).derive(_master_key())


def derive_service_session_key() -> bytes:
    """The HMAC key of a service's process-session keys (32 bytes): it makes a session key
    unguessable from its inputs (an employee's credential is one of them) and rotates with
    the master, which only ends the sessions."""
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=_SERVICE_SESSION_HKDF_INFO
    ).derive(_master_key())


# ---------------------------------------------------------------------------
# Text (message content)
# ---------------------------------------------------------------------------


async def encrypt_message_content(db: AsyncSession, plaintext: str, user_id: UUID) -> bytes:
    """Encrypt plaintext with the user's DEK; returns BYTEA suitable for messages.content."""
    dek = derive_user_dek(user_id)
    row = (
        await db.execute(
            text("SELECT pgp_sym_encrypt(:p, :k)"),
            {"p": plaintext, "k": dek},
        )
    ).scalar_one()
    return row


async def decrypt_message_content(db: AsyncSession, ciphertext: bytes, user_id: UUID) -> str:
    """Decrypt the BYTEA content with the user's DEK; returns the plaintext."""
    dek = derive_user_dek(user_id)
    row = (
        await db.execute(
            text("SELECT pgp_sym_decrypt(:c, :k)"),
            {"c": ciphertext, "k": dek},
        )
    ).scalar_one()
    return row


async def try_decrypt_message_content(
    db: AsyncSession, ciphertext: bytes, user_id: UUID
) -> str | None:
    """``decrypt_message_content`` that returns ``None`` instead of raising when
    the value cannot be opened (a damaged ciphertext, a key that does not match).
    Runs under a savepoint: a failed pgcrypto call aborts its
    statement, and the caller's transaction must stay usable."""
    try:
        async with db.begin_nested():
            return await decrypt_message_content(db, ciphertext, user_id)
    except Exception:  # noqa: BLE001 - an unreadable value is a state, not a crash
        return None


_DECRYPT_MANY_SQL = {
    "text": "SELECT pgp_sym_decrypt(c, :k) FROM unnest(CAST(:cs AS bytea[])) "
    "WITH ORDINALITY AS t(c, i) ORDER BY i",
    "bytes": "SELECT pgp_sym_decrypt_bytea(c, :k) FROM unnest(CAST(:cs AS bytea[])) "
    "WITH ORDINALITY AS t(c, i) ORDER BY i",
}


async def try_decrypt_many(
    db: AsyncSession, ciphertexts: list[bytes], user_id: UUID, *, binary: bool = False
) -> list[Any]:
    """Each of *ciphertexts* decrypted (text, or bytes when *binary*), ``None``
    for one that cannot be opened. The fast path is ONE statement
    for the whole list, under one savepoint (so a clean list costs one statement
    plus the savepoint pair, whatever its length); only when that raises does it
    fall back to one savepointed decrypt per value."""
    if not ciphertexts:
        return []
    dek = derive_user_dek(user_id)
    sql = _DECRYPT_MANY_SQL["bytes" if binary else "text"]
    try:
        async with db.begin_nested():
            rows = (
                (await db.execute(text(sql), {"cs": list(ciphertexts), "k": dek})).scalars().all()
            )
        if len(rows) == len(ciphertexts):
            return [bytes(r) if binary else r for r in rows]
    except Exception:  # noqa: BLE001 - one damaged value fails the statement; found below
        pass
    out: list[Any] = []
    for c in ciphertexts:
        try:
            async with db.begin_nested():
                out.append(
                    await (decrypt_attachment_data if binary else decrypt_message_content)(
                        db, c, user_id
                    )
                )
        except Exception:  # noqa: BLE001
            out.append(None)
    return out


# ---------------------------------------------------------------------------
# Binary (attachment data)
# ---------------------------------------------------------------------------


async def encrypt_attachment_data(db: AsyncSession, plaintext: bytes, user_id: UUID) -> bytes:
    """Encrypt raw image bytes with the user's DEK.

    Uses ``pgp_sym_encrypt_bytea`` (the binary variant of the pgcrypto family)
    so the input need not be valid UTF-8.  The output BYTEA is stored in
    ``message_attachments.data``.
    """
    dek = derive_user_dek(user_id)
    row = (
        await db.execute(
            text("SELECT pgp_sym_encrypt_bytea(:p, :k)"),
            {"p": plaintext, "k": dek},
        )
    ).scalar_one()
    return bytes(row)


async def decrypt_attachment_data(db: AsyncSession, ciphertext: bytes, user_id: UUID) -> bytes:
    """Decrypt the BYTEA attachment data with the user's DEK; returns the raw image bytes."""
    dek = derive_user_dek(user_id)
    row = (
        await db.execute(
            text("SELECT pgp_sym_decrypt_bytea(:c, :k)"),
            {"c": ciphertext, "k": dek},
        )
    ).scalar_one()
    return bytes(row)
