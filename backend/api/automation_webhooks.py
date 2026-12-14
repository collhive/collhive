"""Inbound automation webhook endpoint (token + hmac auth).

Prefix: /api/automations/webhooks
Auth:   NONE of CollHive's usual mechanisms. This route is intentionally its
        own router (not part of backend/api/automations.py's router) so it
        can be included WITHOUT the ``get_current_user_dual`` dependency
        every other automations endpoint carries, and so it's trivially
        greppable as the one exempt route when someone next audits "which
        endpoints don't require login" (mirrors how ``GET /api/tenant/config``
        is exempt for a different reason — branding must load pre-login).
        The caller is anonymous-but-secret-bearing: the ONLY auth is either
        the per-webhook secret in the ``X-Webhook-Secret`` header (verified
        against ``automation_trigger_webhooks.secret_hash``) or an HMAC-SHA256
        signature of the raw body in the row's configured
        ``signature_header`` (verified against the decrypted
        ``encrypted_secret``) — see ``AutomationTriggerWebhook``'s docstring for
        the per-mode storage shape. This route is ALSO exempt from
        ``VersionEnforcementMiddleware``'s ``X-CollHive-App-Version`` check
        (see backend/middleware/version.py) — external callers (a user's
        own script, a third-party service) can't be expected to send a
        CollHive client version header.

credential VERIFICATION (``verify_secret``/``verify_hmac_signature``
— pure crypto over the request, no DB) stays a transport concern in this
router; the sidecar lookup + hmac-secret decryption moved behind
``backend/services/automation_webhooks.py::get_trigger_webhook_auth`` and
the enabled/active run gate behind
``backend/services/automations.py::is_automation_active``.

HMAC scope ("HMAC auth" slice — LOCKED): v1 is generic
HMAC-SHA256 over the RAW request body, hex, tolerating an optional
``sha256=``/``<algo>=`` prefix. Provider-specific timestamped schemes
(Stripe, Slack) are OUT OF SCOPE for this change — see
``backend/automations/webhooks.py``'s module docstring.

Security invariants (the runtime decisions locked in design):
  - No enumeration leak: an unknown ``webhook_id`` and a wrong/missing
    secret/signature return the byte-identical response (401, same body).
    A known-but-disabled/non-active automation ALSO returns the same
    response — once past verification this is arguably not an
    enumeration leak any more (the caller already proved knowledge of a
    valid id+credential), but staying uniform end-to-end is simpler to
    reason about and audit than introducing a second "yes it exists but is
    off" response shape.
  - Runs as the automation's OWNER, inside the read-only autonomy ceiling —
    delegated entirely to ``start_manual_run``/``run_automation``, which
    already enforce this for manual runs; this endpoint does not touch
    identity or the ceiling itself. Unchanged by auth mode.
  - Rate-limited per webhook_id (in-memory, per-process — see
    backend.automations.webhooks._FixedWindowRateLimiter's docstring for the
    documented multi-worker limitation), checked BEFORE auth so an
    unauthenticated flood against one id can't consume unbounded work, and
    keyed uniformly (whether or not the id is real) so counting itself
    leaks nothing about existence.
  - The request never blocks on the LLM run: the automation runs in a
    detached background task (the same ``start_manual_run`` machinery
    "Run now" uses) and this handler returns 202 Accepted immediately.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from backend.api.automations import get_manual_run_session_factory
from backend.automations.manual_run import SessionFactory, start_manual_run
from backend.automations.webhooks import verify_hmac_signature, verify_secret, webhook_rate_limiter
from backend.constants import (
    WEBHOOK_MAX_PAYLOAD_BYTES,
    WEBHOOK_SECRET_HEADER,
)
from backend.db.constants import AutomationTrigger, WebhookAuthType
from backend.services import automation_webhooks as webhooks_svc
from backend.services import automations as automations_svc
from backend.services.errors import InternalStateError, TooManyRunsInFlightError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/automations/webhooks", tags=["automation-webhooks"])

# Identical status/body for "unknown webhook_id", "wrong/missing secret", and
# "known webhook but automation not enabled/active" — see the module
# docstring's no-enumeration-leak invariant.
_AUTH_REJECTED_BODY = {"detail": "Invalid webhook credentials."}


def _rejected() -> JSONResponse:
    return JSONResponse(status_code=401, content=_AUTH_REJECTED_BODY)


@router.post("/{webhook_id}", status_code=202)
async def receive_webhook(
    webhook_id: str,
    request: Request,
    session_factory: Annotated[SessionFactory, Depends(get_manual_run_session_factory)],
) -> Response:
    """Fire a webhook-triggered automation run. See module docstring for the
    security invariants this enforces.
    """
    # --- 1. rate limit — before/independent of auth, uniform regardless of
    # whether webhook_id turns out to be real. -----------------------------
    if not webhook_rate_limiter.allow(webhook_id):
        logger.warning("Webhook rate limit exceeded for webhook_id=%s", webhook_id)
        return JSONResponse(status_code=429, content={"detail": "Rate limit exceeded."})

    # --- 2. payload size cap — checked before parsing, before auth. -------
    # A Content-Length header, when present, lets us reject oversize
    # requests without reading the body at all; the actual byte length is
    # re-checked below regardless (a chunked/absent Content-Length must not
    # bypass the cap).
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > WEBHOOK_MAX_PAYLOAD_BYTES:
                logger.warning(
                    "Webhook payload too large (Content-Length) for webhook_id=%s", webhook_id
                )
                return JSONResponse(status_code=413, content={"detail": "Payload too large."})
        except ValueError:
            pass  # malformed header — fall through to the real body-length check below.

    body_bytes = await request.body()
    if len(body_bytes) > WEBHOOK_MAX_PAYLOAD_BYTES:
        logger.warning("Webhook payload too large for webhook_id=%s", webhook_id)
        return JSONResponse(status_code=413, content={"detail": "Payload too large."})

    # --- 3. auth — constant-time-ish credential verification, no enumeration
    # leak between "unknown id" and "wrong secret/signature". Branches on
    # the row's auth_type; an unknown id (no row at all) falls back to the
    # existing uniform token-shaped dummy compare regardless of which
    # header the caller sent — the design explicitly keeps this path
    # uniform rather than trying to guess an unknown id's intended mode.
    # The sidecar lookup (and, for hmac, the pgcrypto decryption of the
    # shared secret) lives in the service; the verification itself is pure
    # crypto over the request and stays here. -----------------------------
    webhook_auth = await webhooks_svc.get_trigger_webhook_auth(webhook_id)

    if webhook_auth is None:
        verify_secret(request.headers.get(WEBHOOK_SECRET_HEADER), None)
        logger.warning("Webhook auth failed for unknown webhook_id=%s", webhook_id)
        return _rejected()

    authed = False
    if webhook_auth.auth_type == WebhookAuthType.HMAC.value:
        presented_signature = (
            request.headers.get(webhook_auth.signature_header)
            if webhook_auth.signature_header
            else None
        )
        authed = verify_hmac_signature(presented_signature, webhook_auth.hmac_secret, body_bytes)
    else:
        presented_secret = request.headers.get(WEBHOOK_SECRET_HEADER)
        authed = verify_secret(presented_secret, webhook_auth.secret_hash)

    if not authed:
        logger.warning("Webhook auth failed for webhook_id=%s", webhook_id)
        return _rejected()

    # --- 4. the automation must be enabled + active. Unlike a manual "Run
    # now" click (explicit logged-in human intent overrides stored state),
    # an external secret-bearing-but-anonymous caller does NOT get that
    # override — see runner.py's "Webhook runs" docstring section.
    # `webhook_auth.instance_id` is
    # now wired through — resolves the EXACT instance this credential was
    # minted for, rather than re-deriving "the" instance from
    # automation_id alone (the fallback `is_automation_active` still uses
    # for a legacy sidecar row whose instance_id is still NULL). --------
    if not await automations_svc.is_automation_active(
        webhook_auth.automation_id, webhook_auth.instance_id
    ):
        logger.warning("Webhook %s rejected: automation missing/disabled/inactive", webhook_id)
        return _rejected()

    # --- 5. parse the JSON payload (lenient: invalid/absent JSON becomes an
    # empty dict rather than failing the request — a webhook sender's exact
    # body shape is not this endpoint's business to validate). -------------
    payload: dict = {}
    if body_bytes:
        try:
            parsed = json.loads(body_bytes)
            payload = parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            logger.info("Webhook %s payload is not valid JSON — using empty context", webhook_id)

    # --- 6. fire the run — async, as the owner, inside the read-only
    # ceiling (all enforced by start_manual_run/run_automation, not here).
    # Kept minimal per the runtime slice's scope: the whole JSON body is
    # passed through as extra_context["webhook_payload"], which becomes
    # namespace["trigger"]["webhook_payload"] in the DAG executor
    # (backend/automations/graph_runner.py::run_graph).
    # this is NOT auto-flattened into an ai_step's prompt
    # substitution dict — a step's own params must reach it explicitly via
    # a {trigger.webhook_payload} reference (the variable resolver),
    # resolved before the prompt_template's flat {key} substitution runs.
    # An automation whose prompt_template references {webhook_payload}
    # directly, without wiring that indirection, still runs (the token
    # renders literally) but WARNs — see graph_runner.py's
    # _find_unsubstituted_placeholders.
    # start_manual_run now raises
    # InternalStateError for a genuinely missing automation_instances row —
    # that is NOT "already running elsewhere" (this endpoint's own `not
    # started` branch just below), and treating it that way silently
    # dropped the delivery with no signal at all. Caught here, distinctly:
    # a broken automation is this server's own problem (the sender did
    # nothing wrong), so — unlike the benign no-op below — this logs at
    # ERROR and returns 500 rather than swallowing it as 202.
    try:
        started = await start_manual_run(
            webhook_auth.automation_id,
            session_factory=session_factory,
            trigger=AutomationTrigger.WEBHOOK,
            extra_context={"webhook_payload": json.dumps(payload)},
            # Root the run on the trigger step
            # this webhook credential is keyed to. May be None
            # for a pre-step-id legacy row that predates step_id being
            # populated on mint — run_automation's hybrid resolution then falls
            # back to "exactly one trigger step" implicitly, which holds for
            # every automation that can exist today.
            # `webhook_auth.instance_id` was deliberately unwired until a data
            # shape existed that could tell the two paths apart. That
            # shape exists now — `enable_blueprint` lets N users each hold their
            # own instance of the SAME shared blueprint — so re-resolving
            # via `load_instance_for_blueprint(automation_id)` (an arbitrary
            # `.limit(1)`) is no longer equivalent: it could run a DIFFERENT
            # user's instance than the one this credential actually
            # authenticated. Wired through explicitly.
            instance_id=webhook_auth.instance_id,
            trigger_step_id=webhook_auth.step_id,
        )
    except InternalStateError:
        logger.error(
            "Webhook %s: automation %s has no automation_instances row — cannot run",
            webhook_id,
            webhook_auth.automation_id,
        )
        return JSONResponse(status_code=500, content={"detail": "Automation is misconfigured."})
    except TooManyRunsInFlightError:
        # This process is at its
        # RUN_CONCURRENCY_LIMIT — a transient capacity limit, not this
        # delivery's fault, so (unlike the InternalStateError branch
        # above) this is retryable. Mirrors `webhook_rate_limiter`'s own
        # 429 shape above in this same file.
        logger.warning(
            "Webhook %s: too many runs in flight on this process — rejecting with 429",
            webhook_id,
        )
        return JSONResponse(status_code=429, content={"detail": "Too many runs in flight, retry."})

    if not started:
        # A run is already in flight (a scheduler tick, a manual click, or
        # another webhook delivery holds the lock). Replay/idempotency
        # handling is explicitly out of scope for this change — silently accept without starting a
        # second run rather
        # than surfacing a 409 to an automated caller that can't react to it.
        logger.info("Webhook %s: automation already running, this delivery was a no-op", webhook_id)

    return Response(status_code=202)
