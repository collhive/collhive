"""Argon2id password hashing for local accounts.

Thin wrapper over ``argon2-cffi`` (a maintained CFFI binding to the reference
Argon2 implementation) so callers never import ``argon2`` directly and never
have to remember to catch its verification exception. ``PasswordHasher()``'s
own defaults are used as-is (time_cost=3, memory_cost=64 MiB, parallelism=4) —
no repo-local tuning; if these ever need raising for this deployment's
hardware, do it here, once.

Both operations are CPU-bound and measured at ~0.4s each on commodity
hardware at these parameters — on the deliberately
single-worker backend (see ``backend/docker-entrypoint.sh``), running either
synchronously on the event loop stalls every chat WebSocket, the admin
assistant, and the schedulers for the duration. ``hash_password_async`` /
``verify_password_async`` below run the sync functions in a thread via
``asyncio.to_thread`` — every async caller (``backend/services/auth_local.py``)
uses these, never the sync functions directly.
"""

from __future__ import annotations

import asyncio

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from backend.constants import MIN_LOCAL_PASSWORD_LENGTH

_hasher = PasswordHasher()

# A fixed, pre-computed Argon2id hash of an arbitrary password, computed
# ONCE at import time. Verifying an
# incoming password against THIS hash — instead of skipping verification
# entirely — when the real user/hash doesn't exist keeps the cost of a
# failed login comparable whether the email is unknown, the account has no
# password yet, or the account is inactive: without it, those paths return
# in microseconds while a real wrong-password attempt pays the full ~0.4s
# Argon2 cost, a measured 5.6x timing oracle that reveals account
# existence. The dummy hash is never a real credential and never changes.
_DUMMY_PASSWORD_HASH = _hasher.hash(
    "collhive-dummy-hash-for-timing-parity-only-never-a-real-credential"
)


def hash_password(password: str) -> str:
    """Hash *password* with Argon2id. Raises ``ValueError`` if too short.

    Length is validated HERE (not just at the API-schema layer) so every
    caller — the setup-link handler, the change-password handler, and any
    future admin-created-local-account flow — gets the same floor for free.
    """
    if len(password) < MIN_LOCAL_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_LOCAL_PASSWORD_LENGTH} characters long")
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Verify *password* against *password_hash*. Never raises — returns bool.

    A malformed/foreign hash (or any other verification error) is treated as
    a mismatch, never surfaced to the caller as an exception — this is an
    auth decision point, not a place for a stray 500.
    """
    try:
        return _hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False
    except Exception:  # noqa: BLE001 - any other argon2 error is also "no match"
        return False


async def hash_password_async(password: str) -> str:
    """``hash_password`` off the event loop."""
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password_hash: str, password: str) -> bool:
    """``verify_password`` off the event loop."""
    return await asyncio.to_thread(verify_password, password_hash, password)


async def verify_dummy_password_async(password: str) -> None:
    """Spend the SAME Argon2 cost as a real ``verify_password_async`` call
    against the fixed dummy hash, discarding the (always-``False``) result.

    Call this — never skip verification — on every local-login path where
    no real password hash exists to check against (unknown email, no
    password set yet, inactive account) so those paths cost the same as a
    genuine wrong-password attempt.
    """
    await verify_password_async(_DUMMY_PASSWORD_HASH, password)
