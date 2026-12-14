"""Webhook credential minting, secret verification, and rate limiting
(token + hmac auth).

This module is the security core for the inbound webhook trigger: it is
deliberately small and self-contained so the invariants (no plaintext secret
storage, constant-time compare, no enumeration leak, per-webhook rate limit)
are easy to audit in one place. Consumed by:

  - ``backend/api/automations.py::create_automation`` — mints a webhook
    (``mint_webhook``) when the chosen trigger block is ``subtype=webhook``,
    branching on the block's declared ``config.auth_type`` (token vs hmac).
  - ``backend/api/automation_webhooks.py`` — the inbound
    ``POST /api/automations/webhooks/{webhook_id}`` endpoint verifies the
    presented secret (``verify_secret`` for token, ``verify_hmac_signature``
    for hmac) and checks the rate limit (``webhook_rate_limiter``).

HMAC scope ("HMAC auth" slice — LOCKED, do not widen): v1 is
generic HMAC-SHA256 over the RAW request body, presented as lowercase hex,
tolerating an optional ``sha256=``/``<algo>=`` prefix (covers GitHub and any
custom signer). Provider-specific timestamped schemes (Stripe
``t=...,v1=...``, Slack ``v0:ts:body``) are explicitly OUT OF SCOPE — they
need a signed-payload construction plus a replay window that belongs with
the deferred replay/idempotency slice. ``config.provider`` on the
owning block stays a cosmetic label; it does not switch signing schemes.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from backend.constants import WEBHOOK_ID_BYTES, WEBHOOK_RATE_LIMIT_PER_MINUTE, WEBHOOK_SECRET_BYTES

# A fixed dummy hash used to compare against when no webhook row exists for
# the presented webhook_id. Keeps the constant-time compare running the same
# code path (hash + hmac.compare_digest) whether or not the id is real, so
# an unknown id and a wrong secret take a similar amount of work — see
# verify_secret()'s docstring for what this does and does NOT guarantee.
_DUMMY_SECRET_HASH = hashlib.sha256(b"collhive-webhook-unknown-id-dummy-secret").hexdigest()


def mint_webhook() -> tuple[str, str]:
    """Generate a fresh ``(webhook_id, secret)`` pair.

    ``webhook_id`` is the opaque, unguessable URL locator — NOT the
    automation UUID (non-enumerable). ``secret`` is returned to the caller
    exactly once; only its ``hash_secret()`` digest is ever persisted
    (``AutomationTriggerWebhook.secret_hash``).
    """
    webhook_id = secrets.token_urlsafe(WEBHOOK_ID_BYTES)
    secret = secrets.token_urlsafe(WEBHOOK_SECRET_BYTES)
    return webhook_id, secret


def hash_secret(secret: str) -> str:
    """sha256 hex digest of *secret* — the only form ever stored at rest."""
    return hashlib.sha256(secret.encode()).hexdigest()


def verify_secret(presented_secret: str | None, stored_hash: str | None) -> bool:
    """Constant-time-ish verification of a presented webhook secret.

    Returns True only when *stored_hash* is not None (a real webhook row was
    found) AND the sha256 of *presented_secret* matches it via
    ``hmac.compare_digest``.

    When *stored_hash* is None (no webhook row for the presented
    ``webhook_id`` — i.e. an unknown/guessed id), this STILL hashes the
    presented secret and runs ``hmac.compare_digest`` against a fixed dummy
    hash, so the "unknown id" and "wrong secret" paths execute the same
    shape of work and the caller always gets the identical rejection
    (see backend/api/automation_webhooks.py) — this is a best-effort timing
    defense, not an ironclad constant-time guarantee (DB lookup time itself
    still differs), which is why the no-enumeration invariant is primarily
    enforced by returning byte-identical status/body, not by timing alone.
    """
    presented_hash = hashlib.sha256((presented_secret or "").encode()).hexdigest()
    compare_target = stored_hash if stored_hash is not None else _DUMMY_SECRET_HASH
    matches = hmac.compare_digest(presented_hash, compare_target)
    return matches and stored_hash is not None


def _strip_signature_prefix(presented: str) -> str:
    """Strip an optional ``<algo>=`` prefix (e.g. ``sha256=``) from a
    presented signature header value, tolerating GitHub's convention
    (``X-Hub-Signature-256: sha256=<hex>``) as well as a bare hex digest
    with no prefix at all. Only the FIRST ``=`` is treated as a delimiter,
    and only when what precedes it looks like an algorithm token (no
    embedded whitespace) — this is deliberately permissive: worst case a
    prefix-less-but-`=`-containing value fails to verify (safe default),
    never the reverse.
    """
    if "=" in presented:
        algo, _, rest = presented.partition("=")
        if algo and " " not in algo and rest:
            return rest
    return presented


def compute_hmac_hex(secret: str, body: bytes) -> str:
    """HMAC-SHA256(secret, raw body bytes), lowercase hex — the v1 signing
    scheme (see module docstring for the locked scope). Computed over the
    EXACT raw bytes as received, never a re-serialized/re-parsed form.
    """
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_hmac_signature(presented_signature: str | None, secret: str | None, body: bytes) -> bool:
    """Constant-time verification of an HMAC-SHA256 webhook signature.

    Returns True only when *secret* is not None (a real hmac webhook row was
    found and its ``encrypted_secret`` decrypted) AND the presented
    signature — after stripping an optional ``<algo>=`` prefix — matches
    ``compute_hmac_hex(secret, body)`` via ``hmac.compare_digest``.

    When *secret* is None (unknown webhook_id, or a token-mode row — the
    caller should not reach here in that case, but this stays safe either
    way), this still runs a full HMAC computation against a fixed dummy
    secret so the "unknown/wrong-mode" and "wrong signature" paths execute
    the same shape of work — mirrors ``verify_secret``'s no-enumeration-leak
    discipline; see that function's docstring for what this does and does
    NOT guarantee.
    """
    presented = presented_signature or ""
    stripped = _strip_signature_prefix(presented)
    compare_secret = secret if secret is not None else "collhive-webhook-unknown-hmac-dummy-secret"
    expected = compute_hmac_hex(compare_secret, body)
    matches = hmac.compare_digest(stripped, expected)
    return matches and secret is not None


class _FixedWindowRateLimiter:
    """Simple in-memory per-process fixed-window rate limiter, keyed by an
    arbitrary string (here, the presented ``webhook_id`` — whether or not it
    corresponds to a real webhook, so counting itself leaks nothing about
    existence).

    Multi-worker exactness is a KNOWN LIMITATION — each worker process has
    its own counters, so the effective cap across a multi-worker deployment
    is ``limit_per_minute * worker_count``. Same precedent/tradeoff as
    ``backend.api.relay_registry.RelayRegistry`` (in-memory, single-process;
    a shared Redis bus is deferred — see that module's docstring).
    """

    _WINDOW_SECONDS = 60.0

    def __init__(self, limit_per_minute: int) -> None:
        self._limit = limit_per_minute
        self._windows: dict[str, tuple[float, int]] = {}

    def allow(self, key: str) -> bool:
        """Record one attempt for *key* and return whether it is within the cap."""
        now = time.monotonic()
        window_start, count = self._windows.get(key, (now, 0))
        if now - window_start >= self._WINDOW_SECONDS:
            window_start, count = now, 0
        count += 1
        self._windows[key] = (window_start, count)
        return count <= self._limit

    def reset(self) -> None:
        """Clear all counters. Test-only."""
        self._windows.clear()


webhook_rate_limiter = _FixedWindowRateLimiter(WEBHOOK_RATE_LIMIT_PER_MINUTE)
