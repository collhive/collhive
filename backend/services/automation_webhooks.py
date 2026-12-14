"""Service layer for automation webhook-SIDECAR management.

Two capabilities, deliberately kept apart from the definition CRUD
(``services/automations.py``) and the graph save
(``services/automation_graph.py``) so the blueprint/instance split can
build on them independently:

  - **Rotation** (``rotate_webhook_secret``) — the user-facing secret
    replacement for an inbound trigger webhook (rotation slice).
  - **Inbound auth lookup** (``get_trigger_webhook_auth``) — the sidecar
    read the anonymous-but-secret-bearing inbound endpoint
    (``backend/api/automation_webhooks.py``) authenticates against. The
    actual credential VERIFICATION (``verify_secret``/
    ``verify_hmac_signature`` — pure crypto over the request) stays a
    transport concern in that router; only the DB lookups live here.

Sidecar *minting* (``mint_trigger_webhook``/``mint_delivery_webhook``) lives
in ``services/_automations_shared.py`` — it must run INSIDE the create/save
transactions, so it is an in-transaction helper, not a service function.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select

from backend.db.constants import WebhookAuthType
from backend.db.models.automations import AutomationTriggerWebhook
from backend.schemas.automations import AutomationOut
from backend.services import automation_tool_approvals as approvals_svc
from backend.services._automations_shared import (
    automation_out,
    blocked_write_tools_by_block,
    load_automation_owned_by,
    load_automation_with_graph,
    load_own_instance,
    load_own_instance_steps,
    load_webhook_credentials,
    own_persona_info,
    replace_webhook_secret,
    with_secrets,
)
from backend.services._session import session
from backend.services._tenant_config_urls import get_public_url
from backend.services.credential_crypto import decrypt_value
from backend.services.errors import ConflictError, InternalStateError, ValidationError

logger = logging.getLogger(__name__)


async def rotate_webhook_secret(
    user_id: UUID, automation_id: UUID, step_id: UUID | None = None
) -> AutomationOut:
    """Replace ONE of an automation's webhook secrets IN PLACE (the
    rotation slice; extended to a per-step ``step_id`` param, for a private
    automation declaring more than one ``trigger/webhook`` step; a
    blueprint or automation may declare several webhook-trigger steps).

    Same ``webhook_id``/URL, same ``auth_type``/``signature_header`` — only
    the secret changes. **Hard cutover**: the moment this commits, the OLD
    secret is dead (a caller still presenting it gets 401 at the inbound
    endpoint) — there is no dual-secret grace period.

    Ownership-enforced like every other function here (``NotFoundError`` for
    another user's automation). A scheduled automation (no
    ``automation_trigger_webhooks`` row at all) has nothing to rotate →
    ``ConflictError`` (HTTP 409).

    **Disambiguation.** ``create_automation`` always minted at
    most one row (its fixed trigger/action/delivery shape has exactly one
    trigger step), but ``save_automation_graph`` can add more — a private
    automation may genuinely own more than one webhook-trigger credential
    today. Every row for this automation is loaded first:
      - **zero rows** -> ``ConflictError`` (409) — not webhook-triggered.
      - ***step_id* given** -> rotates the ONE row whose OWN ``step_id``
        matches it, or whose OWN ``id`` matches it
        (see the next bullet for why a row's id is ever an accepted token
        here), or ``ValidationError`` (400) if neither matches.
      - **exactly one row, *step_id* omitted** -> rotates it (the
        earlier single-row behaviour, preserved verbatim).
      - **more than one row, *step_id* omitted** -> ``ConflictError``
        (409) naming every candidate in ``.detail["step_ids"]``.
        This list always has EXACTLY ``len(rows)``
        entries — a legacy ``step_id IS NULL`` row (earlier, predates
        per-step credentials) contributes its OWN row ``id`` in place of
        a step id it doesn't have (and the ``step_id`` param above accepts
        it), rather than being silently dropped from the count (an
        earlier version left this list shorter than ``len(rows)`` with
        no explanation, and made a legacy row permanently unreachable via
        ``step_id``).

    The mint + auth-mode UPDATE is ``replace_webhook_secret`` (``_automations_shared.py``) — shared
    with the instance-scoped
    twin (``automation_blueprints.py::rotate_instance_webhook_secret``)
    so both rotates share ONE implementation of the risky
    part (the raw-SQL ``pgp_sym_encrypt`` hmac branch) instead of two
    independently-maintained copies; see that function's own docstring
    for the exact per-auth-mode mechanics.

    The new plaintext secret is returned EXACTLY ONCE on this result —
    same one-time-reveal contract as ``create_automation`` — and is never
    logged.
    """
    async with session() as db:
        automation = await load_automation_owned_by(automation_id, user_id, db)

        result = await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.automation_id == automation.id
            )
        )
        rows = result.scalars().all()
        if not rows:
            raise ConflictError("Automation is not webhook-triggered.")

        if step_id is not None:
            # Matches either the row's OWN
            # step_id, or (for a legacy step_id IS NULL row — see
            # WebhookCredentialOut.step_id's own docstring) the row's OWN
            # id — see the disambiguation branch below for why a legacy
            # row's candidate token is its row id, not a step id it
            # doesn't have.
            matched = [r for r in rows if step_id in (r.step_id, r.id)]
            if not matched:
                raise ValidationError(
                    f"step_id {step_id} does not name a webhook-trigger credential "
                    "of this automation.",
                    status_code=400,
                )
            webhook_row = matched[0]
        elif len(rows) > 1:
            # EVERY row gets a candidate
            # token, even a legacy step_id IS NULL row — using its OWN id
            # in place of a step id it doesn't have, so this list always
            # has exactly len(rows) entries (never silently shorter, and
            # never leaves a legacy row unreachable via step_id).
            candidate_tokens = sorted(
                (r.step_id if r.step_id is not None else r.id for r in rows), key=str
            )
            message = (
                f"This automation has {len(rows)} webhook credentials — pass "
                "step_id to name which one to rotate."
            )
            raise ConflictError(
                message,
                detail={
                    "code": "webhook_step_id_required",
                    "message": message,
                    "step_ids": [str(token) for token in candidate_tokens],
                },
            )
        else:
            webhook_row = rows[0]

        # The mint + two-branch UPDATE is shared with the
        # instance-scoped rotate (services/automation_blueprints.py::
        # rotate_instance_webhook_secret) via ONE helper — see its own
        # docstring for the exact mechanics.
        new_secret = await replace_webhook_secret(db, webhook_row)

        await db.commit()
        automation = await load_automation_with_graph(automation.id, user_id, db)
        instance = await load_own_instance(db, automation.id, user_id)
        if instance is None:
            raise InternalStateError("Automation has no instance — data integrity error.")
        instance_steps = await load_own_instance_steps(db, instance.id)
        blocked_map = await blocked_write_tools_by_block(automation, db, owner_id=user_id)

        logger.info(
            "webhook secret rotated for step %s of automation %s",
            webhook_row.step_id,
            automation.id,
        )

        # The response's webhooks list is
        # built through the SAME canonically-ordered helper every other
        # read site uses, not a hand-rolled sort — see
        # load_webhook_credentials's own docstring.
        webhook_url = (
            f"{(await get_public_url(db)).rstrip('/')}"
            f"/api/automations/webhooks/{webhook_row.webhook_id}"
        )
        webhooks = with_secrets(
            await load_webhook_credentials(db, automation_id=automation.id),
            {webhook_url: new_secret},
        )

        return automation_out(
            automation,
            instance=instance,
            instance_steps=instance_steps,
            include_graph=True,
            blocked_write_tools_by_block=blocked_map,
            webhooks=webhooks,
            persona_info=await own_persona_info(db, automation, user_id),
            needs_tool_approval=await approvals_svc.needs_approval_for(db, user_id, automation),
        )


@dataclass(frozen=True, slots=True)
class TriggerWebhookAuth:
    """What the inbound webhook endpoint needs to authenticate one delivery.

    A frozen value object — never the ORM row (nothing ORM escapes the
    service boundary). Exactly one of ``secret_hash`` (token mode) /
    ``hmac_secret`` (hmac mode) is populated, mirroring the row's
    ``ck_automation_trigger_webhooks_auth_shape`` CHECK.

    ``hmac_secret`` is the DECRYPTED shared secret (pgcrypto,
    ``encrypted_secret``) — reconstituted here, in-process only, because
    HMAC verification must recompute the signature; the transport layer
    must never log or return it. ``step_id`` roots the run (it
    may be None for a legacy row).

    ``hmac_secret`` carries ``repr=False`` so the dataclass's
    default ``__repr__`` never prints it — nothing logs this object today,
    but an accidental future ``logger.debug(auth)``/exception traceback
    should not leak the decrypted secret just because no one thought to
    scrub it. Structural, not behavioural: the field is unchanged for every
    other purpose (equality, direct attribute access).
    """

    automation_id: UUID
    step_id: UUID | None
    auth_type: str
    signature_header: str | None
    secret_hash: str | None
    hmac_secret: str | None = field(repr=False)
    # The instance this credential was minted
    # for, when known. ``None`` for a row minted before the instance was stamped
    # it (falls back to the plain automation_id run gate below, unaffected).
    # It was once populated but unread; it is now read — the inbound endpoint
    # (backend/api/automation_webhooks.py) passes it to
    # ``is_automation_active``, which now load-bearingly discriminates a
    # shared blueprint's N instances by their OWN credential rather than an
    # arbitrary blueprint-wide fallback (see test_two_shared_instances_
    # credentials_resolve_independently in test_automation_webhooks.py).
    instance_id: UUID | None = None


async def get_trigger_webhook_auth(webhook_id: str) -> TriggerWebhookAuth | None:
    """Load the inbound-webhook sidecar for *webhook_id*, or None when no
    such credential exists (the transport layer maps None onto the same
    uniform 401 as a wrong secret — the no-enumeration-leak invariant).

    For an hmac row, decrypts ``encrypted_secret`` via pgcrypto (same
    DEK/pattern as the credentials rekey queries) — the ONLY place in the
    runtime the plaintext hmac secret is reconstituted.
    """
    async with session() as db:
        result = await db.execute(
            select(AutomationTriggerWebhook).where(
                AutomationTriggerWebhook.webhook_id == webhook_id
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None

        hmac_secret: str | None = None
        if row.auth_type == WebhookAuthType.HMAC.value:
            hmac_secret = await decrypt_value(db, row.encrypted_secret)

        return TriggerWebhookAuth(
            automation_id=row.automation_id,
            step_id=row.step_id,
            auth_type=row.auth_type,
            signature_header=row.signature_header,
            secret_hash=row.secret_hash,
            hmac_secret=hmac_secret,
            instance_id=row.instance_id,
        )
