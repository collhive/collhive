"""In-process fixed-window rate limiter for local login attempts.

Deliberately in-process, not a shared store — mirrors the precedent already
documented on ``WEBHOOK_RATE_LIMIT_PER_MINUTE``
(``backend/api/automation_webhooks.py`` / ``backend/constants.py``) and
``backend/api/relay_registry.py``: a shared Redis-backed limiter is a
deferred cross-cutting concern, and multi-worker exactness (each worker
process keeps its own counters) is an accepted limitation for this
single-tenant deployment shape — see ``CLAUDE.md``/``ARCHITECTURE.md``.

Two independent named buckets are used by the local-login endpoint — one
keyed by normalized email, one by client IP — so a burst against a single
address doesn't drown out the per-IP ceiling and vice versa.

``is_blocked`` / ``record_failure`` / ``record_success`` are deliberately
THREE separate operations, not one
check-and-record call, so a caller can record an attempt ONLY when it
actually failed and clear a bucket on success:

  - Every login attempt is answered from behind a REAL reverse proxy in the
    shipped topology (one browser-visible IP per deployment unless
    ``FORWARDED_ALLOW_IPS`` is configured — see ``backend/constants.py`` and
    ``DEPLOYMENT.md``), so counting SUCCESSFUL attempts toward the same
    ceiling as failed ones meant a handful of legitimate sign-ins could
    exhaust the whole deployment's login budget, including the bootstrap
    admin's own OIDC-lockout recovery path.
  - Not resetting the per-email bucket on success meant a targeted string of
    wrong-password guesses against a known admin email, followed by that
    admin's own correct login, left the account's bucket still primed —
    effectively a standing partial lockout that never fully clears on its
    own within the window.
"""

from __future__ import annotations

import time
from collections import defaultdict
from threading import Lock

# key -> list of monotonic FAILURE timestamps within the current window.
_attempts: dict[tuple[str, str], list[float]] = defaultdict(list)
_lock = Lock()


def is_blocked(bucket: str, key: str, *, max_attempts: int, window_seconds: float) -> bool:
    """Whether (*bucket*, *key*) is currently AT the ceiling — records nothing.

    ``max_attempts`` failures already recorded in the trailing
    *window_seconds* means the NEXT attempt is blocked; call this BEFORE
    doing any work for the attempt, then call ``record_failure`` /
    ``record_success`` once its outcome is known.
    """
    now = time.monotonic()
    cutoff = now - window_seconds
    full_key = (bucket, key)
    with _lock:
        recent = [t for t in _attempts[full_key] if t > cutoff]
        _attempts[full_key] = recent
        return len(recent) >= max_attempts


def record_failure(bucket: str, key: str, *, window_seconds: float) -> None:
    """Record one FAILED attempt for (*bucket*, *key*).

    Successful attempts must never call this — see the module docstring.
    """
    now = time.monotonic()
    cutoff = now - window_seconds
    full_key = (bucket, key)
    with _lock:
        recent = [t for t in _attempts[full_key] if t > cutoff]
        recent.append(now)
        _attempts[full_key] = recent


def record_success(bucket: str, key: str) -> None:
    """Clear (*bucket*, *key*)'s recorded failures entirely.

    Called on a SUCCESSFUL login to clear the per-email bucket — a correct password
    should not leave prior wrong guesses still counting against the account.
    """
    full_key = (bucket, key)
    with _lock:
        _attempts.pop(full_key, None)


def reset_all() -> None:
    """Test-only: clear every bucket so test files can run in isolation."""
    with _lock:
        _attempts.clear()
