"""Characterization tests for the per-user DEK derivation.

``derive_user_dek`` had **no** test before this file, and it is the single most
consequential function in the conversation domain: it derives the key every
stored message and attachment is encrypted under.

**Why these are golden-value tests, not behaviour tests.** If the derivation
changes by one byte — a different `info` string, a different salt, a different
length, SHA-512 instead of SHA-256 — nothing raises. Encryption keeps working,
new messages round-trip fine, and the whole suite stays green. What breaks is
*existing* data: every message written under the old derivation becomes
permanently unreadable, in every deployment that has already run. There is no
re-encryption path for ``MESSAGE_ENCRYPTION_KEY`` (unlike ``PGCRYPTO_KEY``'s
rekey endpoint), so that loss is unrecoverable.

So these tests hard-code expected outputs. A diff here is not a test to update —
it is a data-loss incident being caught before release. A later refactor moves these
call sites behind a service; that refactor must leave every value below
unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from unittest.mock import patch

import pytest

from backend.constants import DEFAULT_MESSAGE_ENCRYPTION_KEY, ENV_MESSAGE_ENCRYPTION_KEY
from backend.services._conversations_crypto import derive_user_dek

# A fixed key + fixed user id, so the expected DEK below is reproducible.
FIXED_KEY = "characterization-master-key-do-not-change"
FIXED_USER = uuid.UUID("11111111-2222-3333-4444-555555555555")

# Changed once, deliberately, when the HKDF label was renamed (a fresh start, no stored data
# carried over). Computed from the CURRENT implementation:
#   HKDF(SHA256, length=32, salt=user_id.bytes, info=b"collhive-conversation-content")
#   .derive(FIXED_KEY.encode()).hex()
EXPECTED_DEK = "aa9396c9bd595146507604a7dd6423903482c50c59e48401fbc44cda986acd26"


def _rfc5869_hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    """HKDF-SHA256 written straight from RFC 5869.

    Deliberately does NOT use `cryptography`'s HKDF — the point is to verify the
    golden value against the *specification* rather than against the same code
    path that produced it. A constant copied from the implementation only
    asserts that the implementation returns what it returns.
    """
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()  # extract
    okm, block, counter = b"", b"", 1  # expand
    while len(okm) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        okm += block
        counter += 1
    return okm[:length]


@pytest.fixture
def fixed_master_key(monkeypatch):
    monkeypatch.setenv(ENV_MESSAGE_ENCRYPTION_KEY, FIXED_KEY)
    return FIXED_KEY


# ---------------------------------------------------------------------------
# The golden value
# ---------------------------------------------------------------------------


def test_derivation_is_stable_for_a_known_key_and_user(fixed_master_key):
    """GOLDEN VALUE. If this fails, stored data in existing deployments is
    about to become unreadable. Do not update the constant — find out what
    changed the derivation and revert it."""
    assert derive_user_dek(FIXED_USER) == EXPECTED_DEK


def test_golden_value_matches_an_independent_rfc5869_implementation(fixed_master_key):
    """Cross-check: the constant above is what RFC 5869 says it should be.

    Without this, EXPECTED_DEK would be a value copied from the code it tests —
    circular, and it would happily bless a derivation that was already wrong.
    """
    expected = _rfc5869_hkdf_sha256(
        ikm=FIXED_KEY.encode(),
        salt=FIXED_USER.bytes,
        info=b"collhive-conversation-content",
        length=32,
    ).hex()
    assert expected == EXPECTED_DEK
    assert derive_user_dek(FIXED_USER) == expected


def test_derivation_is_deterministic_across_calls(fixed_master_key):
    """Same inputs must always give the same key — an accidental random salt
    or nonce would encrypt fine and decrypt never."""
    assert derive_user_dek(FIXED_USER) == derive_user_dek(FIXED_USER)


# ---------------------------------------------------------------------------
# Per-user isolation — the security property the whole design rests on
# ---------------------------------------------------------------------------


def test_different_users_get_different_keys(fixed_master_key):
    """The point of per-user derivation: compromising one user's DEK must not
    expose anyone else's conversations."""
    a = derive_user_dek(uuid.UUID("aaaaaaaa-0000-0000-0000-000000000001"))
    b = derive_user_dek(uuid.UUID("aaaaaaaa-0000-0000-0000-000000000002"))
    assert a != b


def test_user_ids_differing_by_one_bit_give_unrelated_keys(fixed_master_key):
    """HKDF must diffuse: two nearly-identical user ids must not produce
    nearly-identical keys. A truncation or a weak salt would show up here."""
    a = derive_user_dek(uuid.UUID("00000000-0000-0000-0000-000000000000"))
    b = derive_user_dek(uuid.UUID("00000000-0000-0000-0000-000000000001"))
    assert a != b
    # No shared prefix beyond what chance would give.
    shared = sum(1 for x, y in zip(a, b, strict=False) if x == y)
    assert shared < len(a) // 2, f"keys share {shared}/{len(a)} chars — poor diffusion"


# ---------------------------------------------------------------------------
# The master key actually drives the result
# ---------------------------------------------------------------------------


def test_changing_the_master_key_changes_every_derived_key(monkeypatch):
    """This is *why* MESSAGE_ENCRYPTION_KEY can never be rotated: the same user
    derives a different DEK, so their existing ciphertext stops decrypting.

    Asserting it here means the never-rotate rule in DEPLOYMENT.md is backed by
    a test rather than by prose alone."""
    monkeypatch.setenv(ENV_MESSAGE_ENCRYPTION_KEY, "master-key-one")
    first = derive_user_dek(FIXED_USER)
    monkeypatch.setenv(ENV_MESSAGE_ENCRYPTION_KEY, "master-key-two")
    second = derive_user_dek(FIXED_USER)
    assert first != second


def test_falls_back_to_the_dev_default_when_env_is_unset(monkeypatch):
    """Unset env → the documented dev default, not a crash and not an empty key.

    An empty master key would still 'work' — deriving a valid-looking DEK from
    b"" — which is exactly the silent-weak-crypto failure worth pinning.
    """
    monkeypatch.delenv(ENV_MESSAGE_ENCRYPTION_KEY, raising=False)
    with_unset = derive_user_dek(FIXED_USER)

    monkeypatch.setenv(ENV_MESSAGE_ENCRYPTION_KEY, DEFAULT_MESSAGE_ENCRYPTION_KEY)
    with_explicit_default = derive_user_dek(FIXED_USER)

    assert with_unset == with_explicit_default


def test_master_key_is_read_at_call_time_not_import_time(monkeypatch):
    """`_master_key()` reads os.environ on every call.

    This is load-bearing for the tests above (monkeypatch works) and for the
    rekey/restart story: a module-level cache would mean an env change needed a
    process restart to take effect, silently.
    """
    monkeypatch.setenv(ENV_MESSAGE_ENCRYPTION_KEY, "key-alpha")
    alpha = derive_user_dek(FIXED_USER)
    monkeypatch.setenv(ENV_MESSAGE_ENCRYPTION_KEY, "key-beta")
    beta = derive_user_dek(FIXED_USER)
    monkeypatch.setenv(ENV_MESSAGE_ENCRYPTION_KEY, "key-alpha")
    alpha_again = derive_user_dek(FIXED_USER)

    assert alpha != beta
    assert alpha == alpha_again, "the key is being cached somewhere it should not be"


# ---------------------------------------------------------------------------
# Shape — pgcrypto has to accept this as a passphrase
# ---------------------------------------------------------------------------


def test_dek_is_64_lowercase_hex_chars(fixed_master_key):
    """32 bytes, hex-encoded. The value is handed to pgcrypto as a passphrase
    string; a bytes/str mix-up or a length change would alter every key."""
    dek = derive_user_dek(FIXED_USER)
    assert len(dek) == 64
    assert dek == dek.lower()
    int(dek, 16)  # raises if not hex


def test_derivation_parameters_are_the_expected_ones(fixed_master_key):
    """Pins HKDF's inputs directly, so a diff names WHICH parameter moved.

    Without this, a changed `info` or `salt` shows up only as the golden value
    failing, with no indication of why.
    """
    with patch("backend.services._conversations_crypto.HKDF", wraps=None) as mock_hkdf:
        instance = mock_hkdf.return_value
        instance.derive.return_value = b"\x00" * 32
        derive_user_dek(FIXED_USER)

    kwargs = mock_hkdf.call_args.kwargs
    assert kwargs["length"] == 32
    assert kwargs["salt"] == FIXED_USER.bytes, "salt must be the raw user-id bytes"
    assert kwargs["info"] == b"collhive-conversation-content"
    assert kwargs["algorithm"].name == "sha256"


def test_salt_is_the_uuid_bytes_not_its_string_form(fixed_master_key):
    """A subtle, catastrophic variant: `str(user_id).encode()` (36 chars) instead
    of `user_id.bytes` (16). Both 'work'; only one matches existing data."""
    import os as _os

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    wrong = (
        HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=str(FIXED_USER).encode(),
            info=b"collhive-conversation-content",
        )
        .derive(_os.environ[ENV_MESSAGE_ENCRYPTION_KEY].encode())
        .hex()
    )

    assert derive_user_dek(FIXED_USER) != wrong
