"""User-facing Automations API.

Prefix: /api/automations
Auth:   current user (Bearer or session cookie — same as /api/conversations).
Scope:  every read/write is scoped to the authenticated user_id.
        A user can ONLY see and modify their own automations — this is a security
        boundary enforced per query by the service layer
        (backend/services/automations.py's ``load_automation_owned_by``/
        ``load_automation_with_graph`` ownership chokepoints).

Thin transport adapter: every handler below resolves the caller,
delegates to the automations service layer, and translates its domain errors
into HTTP responses via ``_translate_service_errors``. No queries, no ORM,
no session here. The business logic lives in:

  backend/services/automations.py           — definition CRUD, run-state,
                                             scheduling-cursor writes, the
                                             manual-run pre-check
  backend/services/automation_graph.py      — the whole-graph save (PUT
                                             /{id}/graph) + read-only validate
  backend/services/automation_webhooks.py   — webhook-secret rotation (the
                                             inbound endpoint's sidecar reads
                                             live there too)
  backend/services/automation_blueprints.py: published admin blueprints
                                             the caller can enable
                                             (GET /blueprints, POST/DELETE
                                             /blueprints/{id}/enable — the
                                             DELETE is a SOFT disable) plus
                                             the caller's own instance-scoped
                                             surface (PATCH/DELETE
                                             /blueprints/{id}/instance,
                                             POST .../instance/run,
                                             POST .../instance/resume,
                                             POST .../instance/webhook/rotate
)
  backend/services/automation_deliveries.py — GET
                                             /deliveries — the caller's own
                                             chat-bound run deliveries,
                                             newest first (feeds the chat's
                                             delivery-thread strip)

The three MVP automation steps created by POST /api/automations, the
runner/scheduler param-key contract (``interval_seconds``/``cron``/``timezone`` on
the trigger step; ``prompt_template`` rendering; delivery dispatch by
``block.kind``), and the RBAC visibility filter on GET /blocks are
documented on the service functions and unchanged by the service extraction.

every ``AutomationOut`` below is now built from the CALLER's
own ``AutomationInstance``/``AutomationInstanceStep`` rows merged over the
blueprint definition — ``enabled``/``status``/``last_run_at``/``last_error``
and each step's ``next_run_at``/``delivery_conversation_id`` all live on the
instance (migration 0094 dropped the blueprint's own now-superseded
columns); ``AutomationOut`` also carries ``instance_id``/``blueprint_id`` so
a client can tell the two ids apart.

Webhook trigger runtime (TOKEN + HMAC auth): a
`trigger/webhook`-block automation mints a per-automation credential on
create (see the service's create_automation); the inbound
`POST /api/automations/webhooks/{webhook_id}` endpoint lives in a SEPARATE
router (backend/api/automation_webhooks.py) — deliberately not on this
router, since it must be exempt from this router's implicit
get_current_user_dual auth (the caller is anonymous-but-secret-bearing, not
a logged-in CollHive user) and from the X-CollHive-App-Version check.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from backend.auth.dual import get_current_user_dual
from backend.automations.manual_run import (
    SessionFactory,
    get_manual_run_session_factory,
    start_manual_run,
)
from backend.automations.rerun import RERUN_CONTINUE, RERUN_RETRY
from backend.constants import (
    AUTOMATION_DELIVERIES_DEFAULT_LIMIT,
    AUTOMATION_DELIVERIES_MAX_LIMIT,
    AUTOMATION_MIN_POLL_INTERVAL_SECONDS,
    AUTOMATION_RUN_HISTORY_DEFAULT_LIMIT,
    AUTOMATION_RUN_HISTORY_MAX_LIMIT,
)
from backend.db.constants import AutomationBlockKind
from backend.schemas.automations import (
    AutomationBlockOut,
    AutomationCreate,
    AutomationDeliveryOut,
    AutomationGraphSave,
    AutomationOut,
    AutomationPersonalSkillOption,
    AutomationRunOut,
    AutomationRunRequest,
    AutomationRunResponse,
    AutomationUpdate,
    BlueprintEnableRequest,
    BlueprintOut,
    GraphValidateResponse,
    GraphValidationErrorResponse,
    InstanceUpdateRequest,
    SchedulePreviewRequest,
    SchedulePreviewResponse,
    SchedulePreviewWindow,
    StepToolApprovalsIn,
    StepToolAsksOut,
)
from backend.schemas.cron_schedule import CronScheduleError, preview_cron_schedule
from backend.services import automation_blueprints as blueprints_svc
from backend.services import automation_deliveries as deliveries_svc
from backend.services import automation_graph as graph_svc
from backend.services import automation_run_actions as run_actions_svc
from backend.services import automation_tool_approvals as approvals_svc
from backend.services import automation_webhooks as webhooks_svc
from backend.services import automations as svc
from backend.services.actor import Actor
from backend.services.automation_graph import GraphValidationFailedError
from backend.services.errors import (
    ConflictError,
    InternalStateError,
    NotFoundError,
    TooManyRunsInFlightError,
    ValidationError,
)

router = APIRouter(prefix="/api/automations", tags=["automations"])


@contextmanager
def _translate_service_errors():
    """Map the automations services' domain errors onto this transport's
    HTTP responses — the one place the mapping is written:

      NotFoundError               -> 404 (unknown OR another user's automation
                                    — indistinguishable, deliberately)
      ValidationError             -> its ``status_code`` hint (400 for bad
                                    block ids / schedules / delivery URLs /
                                    ambiguous manual-run triggers, 422 for a
                                    bad ``trigger_step_id``)
      ConflictError               -> 409 (stale graph version, resume of a
                                    non-error automation, rotating a
                                    non-webhook automation, enabling a
                                    blueprint already enabled, enabling one
                                    that pins a skill the caller isn't
                                    granted, resuming an instance that
                                    isn't in status='error'
                                    — or rotating an
                                    automation/instance with more than one
                                    webhook credential and no `step_id`
                                    disambiguating which one).
                                    `e.detail` carries a
                                    structured payload for callers whose
                                    409 body is more than a plain message
                                    (e.g. `{"code": "webhook_step_id_
                                    required", "step_ids": [...]}` — see
                                    `rotate_webhook_secret`'s own
                                    docstring) — `None` (the default) falls
                                    back to `str(e)`, unaffected for every
                                    pre-existing ConflictError call site in
                                    this router that passes no detail.
      GraphValidationFailedError  -> 422 with the full field-addressable
                                    ``GraphValidationIssue`` list as the
                                    ``detail`` array (the codegen-declared
                                    ``GraphValidationErrorResponse`` shape)
      InternalStateError          -> 500 (data-integrity-only: an automation
                                    missing its own instance row, or an
                                    instance missing its trigger step — see
                                    services/automations.py's own raise
                                    sites. NOT "missing seed blocks" any
                                    more: the seeded-default block
                                    resolution that used to raise this on
                                    an unseeded DB was removed:
                                    trigger_block_id/delivery_
                                    block_id are required now, so a bad
                                    block id is a ValidationError/400, not
                                    this)
      TooManyRunsInFlightError    -> 429 (this PROCESS already has
                                    RUN_CONCURRENCY_LIMIT manual/webhook
                                    runs in flight; a capacity limit,
                                    distinct from the per-automation
                                    "already running" 409 below `start_
                                    manual_run`'s own `not started` check
                                    raises for)
    """
    try:
        yield
    except NotFoundError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e)) from e
    except GraphValidationFailedError as e:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            [i.model_dump(mode="json") for i in e.issues],
        ) from e
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e
    except ConflictError as e:
        raise HTTPException(
            status.HTTP_409_CONFLICT, e.detail if e.detail is not None else str(e)
        ) from e
    except InternalStateError as e:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(e)) from e
    except TooManyRunsInFlightError as e:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(e)) from e


async def _caller_id(actor: Actor = Depends(get_current_user_dual)) -> UUID:
    """The caller's id, and nothing else.

    ``get_current_user_dual`` returns a frozen ``Actor``; the
    automations services are user-scoped like ``services/conversations.py``
    and never branch on role, so only the id crosses into them.
    """
    return actor.id


CallerId = Annotated[UUID, Depends(_caller_id)]


# ---------------------------------------------------------------------------
# POST /api/automations/schedule/preview
# ---------------------------------------------------------------------------


@router.post("/schedule/preview", response_model=SchedulePreviewResponse)
async def preview_schedule(
    body: SchedulePreviewRequest,
    _caller: CallerId,
) -> SchedulePreviewResponse:
    """The summary and next 3 run times (UTC) of a ``cron`` + ``timezone`` —
    what the schedule editor shows (decision 2026-11-17).

    Any signed-in user; touches no table. Computed by the same function as the
    scheduler (``backend.schemas.cron_schedule``), with the scheduler's minimum
    gap, so the editor and the scheduler cannot disagree. An unusable schedule
    answers ``valid=false`` with the reason, not an error status.
    """
    try:
        summary, runs = preview_cron_schedule(
            body.cron,
            body.timezone,
            datetime.now(UTC),
            min_gap_seconds=AUTOMATION_MIN_POLL_INTERVAL_SECONDS,
            jitter_seconds=body.jitter_seconds,
        )
    except CronScheduleError as exc:
        return SchedulePreviewResponse(valid=False, error=str(exc))
    # With a spread each occurrence is a window start: the run is
    # a random second in [start, start + jitter_seconds], never the start itself.
    spread = timedelta(seconds=body.jitter_seconds) if body.jitter_seconds is not None else None
    return SchedulePreviewResponse(
        valid=True,
        summary=summary,
        next_runs=runs,
        windows=[
            SchedulePreviewWindow(start=r, window_end=r + spread if spread else None) for r in runs
        ],
    )


# ---------------------------------------------------------------------------
# GET /api/automations/blocks
# ---------------------------------------------------------------------------


@router.get("/blocks", response_model=list[AutomationBlockOut])
async def list_blocks(
    user_id: CallerId,
    kind: Annotated[
        AutomationBlockKind,
        Query(
            description=(
                "Which block kind to list. Defaults to 'action' (the original "
                "behaviour — every existing caller is unaffected). Pass "
                "'trigger' to list trigger blocks instead (used to offer a 'webhook' "
                "trigger option alongside the default 'scheduled' one)."
            ),
        ),
    ] = AutomationBlockKind.ACTION,
    automation_id: Annotated[
        UUID | None,
        Query(
            description=(
                "Scope the catalogue to one of the caller's OWN "
                "automations (404 otherwise): a block naming a skill is listed "
                "only when that automation's persona offers it; a block with no "
                "skill is always listed. Omit for the caller's whole reachable "
                "catalogue (the create flow, before an automation exists)."
            ),
        ),
    ] = None,
    persona_id: Annotated[
        UUID | None,
        Query(
            description=(
                "The create flow's scope, before an automation exists: "
                "the same persona scoping as automation_id, for a persona the caller "
                "is connected to and may use (404 otherwise). Not with automation_id."
            ),
        ),
    ] = None,
) -> list[AutomationBlockOut]:
    """List enabled blocks of the given ``kind`` the authenticated user can compose from.

    Visibility filter (both-gates alignment): a block with
    ``required_skill_id IS NULL`` is always shown. A block with a non-NULL
    ``required_skill_id`` is only shown when the caller passes
    ``check_skill_dispatchable`` for that skill — one of their connected
    personas offers it, the same predicate a dispatch of that
    skill applies. This
    filter applies uniformly regardless of ``kind``.

    NOTE: this is a **visibility/UX filter**, not a security boundary.  The
    real security gates are the runtime access checks (the Supervisor's
    selected-persona gate + ``check_skill_access`` in ``agents/groups/base.py``) and the autonomy
    ceiling applied by the runner. Filtering here prevents users from being
    offered blocks they cannot actually use, reducing confusion from
    automations that would silently no-op.

    Each returned block's ``blocked_write_tools`` previews which of its skill's
    declared tools the read-only autonomy ceiling would fail-safe-block at dispatch
    time — see ``blocked_write_tools_by_listed_block`` in
    ``backend/services/_automations_shared.py``.
    Lets the compose-UI's block picker render an unavailable write block as
    visible-but-disabled instead of omitting it outright.
    """
    with _translate_service_errors():
        return await svc.list_user_blocks(user_id, kind, automation_id, persona_id)


# ---------------------------------------------------------------------------
# GET /api/automations/blueprints
# ---------------------------------------------------------------------------


@router.get("/blueprints", response_model=list[BlueprintOut])
async def list_blueprints(user_id: CallerId) -> list[BlueprintOut]:
    """List admin blueprints the caller can enable or already has.

    A ``automations.user_id IS NULL`` row is visible here if it is
    ``published`` OR the caller already has their own ``AutomationInstance``
    of it — an
    unpublished blueprint the caller has never enabled does NOT appear, but
    one they already enabled STAYS visible (with ``published: false``) even
    after an admin unpublishes it, so they can see and manage it rather than
    losing track of a still-running automation. Another user's private
    automation never appears, regardless of publish state. Each entry
    carries ``enabled_for_me``/``instance_id`` so the client can render
    "Enable" vs. "Enabled" without a second round trip, and ``published``
    so it can render "no longer offered" for the unpublished-but-enabled
    case. The admin authoring surface for these is
    ``/api/admin/automation-blueprints``.
    """
    with _translate_service_errors():
        return await blueprints_svc.list_available_blueprints(user_id)


# ---------------------------------------------------------------------------
# POST/DELETE /api/automations/blueprints/{id}/enable
# ---------------------------------------------------------------------------


@router.post("/blueprints/{blueprint_id}/enable", response_model=AutomationOut)
async def enable_blueprint(
    blueprint_id: UUID,
    user_id: CallerId,
    body: BlueprintEnableRequest | None = None,
) -> AutomationOut:
    """Enable a published blueprint — creates the caller's own instance.

    404 for an unknown or unpublished/private blueprint id (indistinguishable,
    same posture as every other automations lookup here). 400 when the
    blueprint uses a disabled block, when
    ``body.params`` references an unknown step id or an undeclared param
    key, or leaves a step's required param unset, or when the blueprint's
    delivery step is ``delivery/webhook`` and ``body.delivery_target_url``
    is missing or SSRF-rejected. 409 when the caller has already enabled
    this blueprint (``UNIQUE(blueprint_id, user_id)``), or when a
    ``library_skill`` step pins a skill the caller's role isn't granted
    — that 409 names the skill's GROUP, never the
    skill itself.

    A webhook-triggered and/or webhook-delivering blueprint mints a
    per-instance credential on enable — every ``trigger/webhook`` step gets
    its OWN row (no cap on how many a blueprint
    may declare), each returned exactly once as one entry of
    ``AutomationOut.webhooks``. A webhook-delivering blueprint's outbound
    secret is unaffected (still one delivery step,
    ``delivery_webhook_secret``) — same one-time-reveal
    contract ``POST /api/automations`` has always had.

    See ``backend.services.automation_blueprints.enable_blueprint`` for the
    full validation order.
    """
    with _translate_service_errors():
        return await blueprints_svc.enable_blueprint(
            user_id, blueprint_id, body or BlueprintEnableRequest()
        )


@router.delete("/blueprints/{blueprint_id}/enable", status_code=status.HTTP_204_NO_CONTENT)
async def disable_blueprint(blueprint_id: UUID, user_id: CallerId) -> None:
    """**SOFT** disable a blueprint the caller previously enabled —
    sets the caller's own instance
    ``enabled=False``. The instance row, its instance-steps, its
    ``automation_runs`` history, and any webhook sidecars all SURVIVE;
    idempotent (disabling an already-disabled instance is still 204).
    Never touches the shared blueprint row, or any OTHER user's instance of
    it. 404 when the caller has no instance of this blueprint to disable.

    To re-enable, use ``PATCH .../instance`` with ``enabled: true`` — NOT a
    second ``POST .../enable``, which 409s against the still-existing
    instance row. For the destructive, history-discarding alternative, use
    ``DELETE .../instance`` instead.
    """
    with _translate_service_errors():
        await blueprints_svc.disable_blueprint(user_id, blueprint_id)


# ---------------------------------------------------------------------------
# PATCH/DELETE /api/automations/blueprints/{id}/instance — the caller's own
# instance surface
# ---------------------------------------------------------------------------


@router.get("/blueprints/{blueprint_id}/instance", response_model=AutomationOut)
async def get_instance(blueprint_id: UUID, user_id: CallerId) -> AutomationOut:
    """The caller's own instance detail for a blueprint they may not have
    authored — the plain-read instance-scoped
    twin the mutating routes below never needed until the automation instance view
    needed to (re)load an instance's detail without mutating it. See
    ``backend.services.automation_blueprints.get_instance`` for why the
    general ``GET /{id}`` cannot serve this (it 404s a shared blueprint for
    every enabler, by ownership design).

    404 when the caller has no instance of this blueprint.
    """
    with _translate_service_errors():
        return await blueprints_svc.get_instance(user_id, blueprint_id)


@router.patch("/blueprints/{blueprint_id}/instance", response_model=AutomationOut)
async def update_instance(
    blueprint_id: UUID,
    body: InstanceUpdateRequest,
    user_id: CallerId,
) -> AutomationOut:
    """Partially update the caller's own instance of a blueprint they may
    not have authored. Writes ONLY the
    caller's own ``automation_instances``/``automation_instance_steps``
    rows — never the shared blueprint definition (unlike ``PATCH /{id}``,
    reachable only for a blueprint the caller themselves authored).

    See ``InstanceUpdateRequest``/``backend.services.automation_blueprints.
    update_instance`` for the field semantics and processing order. 404
    when the caller has no instance. 400 for an unknown step id, an
    undeclared param key, a missing required param, or an empty schedule.
    """
    with _translate_service_errors():
        return await blueprints_svc.update_instance(user_id, blueprint_id, body)


@router.delete("/blueprints/{blueprint_id}/instance", status_code=status.HTTP_204_NO_CONTENT)
async def delete_instance(blueprint_id: UUID, user_id: CallerId) -> None:
    """**HARD** delete the caller's own instance — the destructive counterpart to ``DELETE
    .../enable``'s soft disable. CASCADEs the instance's ``automation_instance_steps``,
    ``automation_runs`` (run history, destroyed), and any webhook sidecars
    (credentials, destroyed — a later re-enable mints fresh ones). The
    monitoring conversation is NOT deleted (the FK runs the other way —
    deleting it would clear this row, not vice versa) and messages tagged
    by a deleted run keep their content, only the run-provenance tag is
    cleared (``ON DELETE SET NULL``). Never touches the shared blueprint
    row, or any OTHER user's instance of it. 404 when the caller has no
    instance to delete.
    """
    with _translate_service_errors():
        await blueprints_svc.delete_instance(user_id, blueprint_id)


# ---------------------------------------------------------------------------
# POST /api/automations/blueprints/{id}/instance/run — manual run of MY
# instance
# ---------------------------------------------------------------------------


@router.post(
    "/blueprints/{blueprint_id}/instance/run",
    response_model=AutomationRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def run_instance(
    blueprint_id: UUID,
    user_id: CallerId,
    session_factory: Annotated[SessionFactory, Depends(get_manual_run_session_factory)],
) -> AutomationRunResponse:
    """Trigger an immediate run of the CALLER's own instance of a
    blueprint they may not have authored — the instance-scoped twin of
    ``POST /{id}/run``. Same 202-background
    contract; see that route's own docstring for the general shape.

    404 when the caller has no instance. Runs the caller's OWN resolved
    instance explicitly (``start_manual_run(..., instance_id=...)``) — for
    a shared blueprint with N enablers, the blueprint id alone no longer
    identifies which instance to run (mirrors the webhook receiver's own
    instance-scoped run). A run already in flight for this instance → 409 Conflict.
    """
    with _translate_service_errors():
        instance_id = await blueprints_svc.precheck_instance_run(user_id, blueprint_id)

    with _translate_service_errors():
        started = await start_manual_run(
            blueprint_id, session_factory=session_factory, instance_id=instance_id
        )
    if not started:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This automation is already running.",
        )

    return AutomationRunResponse(automation_id=blueprint_id, status="started")


# ---------------------------------------------------------------------------
# POST /api/automations/blueprints/{id}/instance/resume — recover the
# caller's own instance from status='error'
# ---------------------------------------------------------------------------


@router.post("/blueprints/{blueprint_id}/instance/resume", response_model=AutomationOut)
async def resume_instance(blueprint_id: UUID, user_id: CallerId) -> AutomationOut:
    """Explicitly resume the CALLER's own instance stuck in
    ``status='error'`` — the instance-scoped twin of ``POST /{id}/resume``.
    Writes ONLY the caller's own instance
    (never the shared blueprint definition). See ``POST /{id}/resume``'s
    docstring for the general resume semantics.

    404 when the caller has no instance. 409 when status is not 'error'.
    """
    with _translate_service_errors():
        return await blueprints_svc.resume_instance(user_id, blueprint_id)


# ---------------------------------------------------------------------------
# POST /api/automations/blueprints/{id}/instance/webhook/rotate — the
# caller's own instance's inbound webhook credential
# ---------------------------------------------------------------------------


@router.post("/blueprints/{blueprint_id}/instance/webhook/rotate", response_model=AutomationOut)
async def rotate_instance_webhook_secret(
    blueprint_id: UUID,
    user_id: CallerId,
    step_id: Annotated[
        UUID | None,
        Query(
            description=(
                "Which trigger/webhook step's credential to rotate — issue "
                "REQUIRED when this instance owns more "
                "than one (409 naming every candidate in the response body's "
                "step_ids); optional (rotates the sole one) when it owns "
                "exactly one. Accepts either a real step id, or — the only "
                "value ever accepted for a legacy credential that predates "
                "per-step ids (its own webhooks[].step_id is null) — that "
                "credential's own row id, exactly as the 409's step_ids "
                "listed it."
            )
        ),
    ] = None,
) -> AutomationOut:
    """Replace ONE of the CALLER's own instance's inbound webhook secrets IN
    PLACE — the instance-scoped twin of ``POST /{id}/webhook/rotate`` (extended to a per-step
    ``step_id`` param), reachable for a blueprint the caller merely enabled rather than authored.
    Same ``webhook_id``/URL, same ``auth_type``/``signature_header`` — only the
    secret changes; same **hard cutover** (the OLD secret 401s at the
    inbound endpoint the instant this commits).

    Writes ONLY the caller's own ``automation_trigger_webhooks`` row (keyed
    on THIS instance — the real 1:1 key is ``(instance_id, step_id)``,
    not ``automation_id``, the moment more than one user has enabled the
    same shared blueprint) — never another enabler's credential, and never
    the shared blueprint definition itself.

    404 when the caller has no instance of *blueprint_id*, or when
    *blueprint_id* names the caller's own PRIVATE automation rather than a
    shared blueprint (use ``POST /{id}/webhook/rotate`` for that). 409 when
    this instance has no webhook credential to rotate (a scheduled
    automation), or when it owns more than one and *step_id* was omitted —
    see the parameter's own description. 400 when *step_id* is given but
    doesn't name one of this instance's own webhook credentials.

    The new plaintext secret is returned EXACTLY ONCE in this response, on
    the rotated entry of ``AutomationOut.webhooks`` — same one-time-reveal
    contract as ``enable_blueprint``/the private rotate — and is never
    logged.

    See ``backend.services.automation_blueprints.rotate_instance_webhook_secret``
    for the full rationale and the exact rotation mechanics (shared
    verbatim with the private rotate).
    """
    with _translate_service_errors():
        return await blueprints_svc.rotate_instance_webhook_secret(user_id, blueprint_id, step_id)


# ---------------------------------------------------------------------------
# POST /api/automations
# ---------------------------------------------------------------------------


@router.post("", response_model=AutomationOut, status_code=status.HTTP_201_CREATED)
async def create_automation(
    body: AutomationCreate,
    user_id: CallerId,
) -> AutomationOut:
    """Create a new automation owned by the current user.

    **It belongs to one persona.** ``persona_id`` is required — a
    persona the caller is connected to and may use (anything else is a 400
    that names nothing). It is fixed for good: no PATCH or graph-save field
    changes it. Every AI step runs as that persona.

    Three steps are created atomically:
      1. trigger  (role=trigger,  position=0) — resolved trigger block (see
                   below) + schedule params (scheduled) or empty params (webhook).
      2. action   (role=action,   position=0) — chosen action block + action_params.
      3. delivery (role=delivery, position=1) — delivery block + empty params.

    A matching ``automation_edges`` chain (trigger -> action -> delivery,
    plain edges — ``outcome_key`` NULL, since a new automation has no condition
    step) is created in the same transaction, so the DAG is TRUE for
    every automation from the moment it's created — not just backfilled for
    ones that pre-date the graph model (see migration 0079).
    ``run_graph`` (``backend/automations/graph_runner.py``) runs along these
    edges.

    Trigger resolution (``trigger_block_id`` is REQUIRED): the id of an enabled trigger block the
    caller may use — there is no seeded-default fallback any more (the old omitted-means-
    "the seeded scheduled block" resolution used a bare
    ``scalar_one_or_none()`` that raised 500 the moment a second enabled
    ``trigger/scheduled`` block existed). Missing entirely → 422
    (Pydantic); not a valid enabled trigger block → 400. When the resolved
    block's ``subtype == 'scheduled'``, ``schedule`` is required,
    ``next_run_at`` is computed from it. When its ``subtype == 'webhook'``,
    ``schedule`` is ignored, ``next_run_at`` stays NULL, and a webhook
    credential is minted (``mint_webhook`` — opaque
    ``webhook_id`` + high-entropy secret) whose storage branches on the
    block's declared ``config.auth_type``:
      token — only the secret's sha256 hash is persisted (``secret_hash``).
      hmac  — the secret is persisted reversibly-ENCRYPTED
              (``encrypted_secret``, pgcrypto) because HMAC verification
              needs it back to recompute the signature; ``signature_header``
              is snapshotted from the block's config alongside it.
    Either way the plaintext secret is returned exactly once in this
    response's ``webhooks[].secret`` (alongside ``.url``/``.auth_mode``/
    ``.signature_header`` so the caller-facing reveal UI knows which
    instructions to show) — never retrievable again.

    The delivery step uses role=delivery (migration 0069);
    the runner identifies it by block.kind == AutomationBlockKind.DELIVERY.

    Delivery resolution (``delivery_block_id`` is
    REQUIRED): the id of an enabled ``kind=delivery`` block
    the caller may use — there is no seeded-default fallback any more (the
    old omitted-means-"the seeded chat block" resolution used a bare
    ``scalar_one_or_none()`` that raised 500 the moment a second enabled
    ``delivery/chat`` block existed). Missing entirely → 422 (Pydantic); not
    a valid enabled delivery block → 400. Where the delivered message lands
    is unchanged by this endpoint.

    Outbound delivery/webhook: when the resolved delivery
    block's ``subtype == 'webhook'``, ``body.delivery_target_url`` is
    REQUIRED (400 if missing) and is SSRF-validated
    (``backend.automations.delivery_webhook.validate_delivery_url`` — 400 on
    reject). CollHive GENERATES the signing secret
    (symmetric with the inbound trigger webhook), stores it reversibly
    ENCRYPTED regardless of ``auth_type`` (unlike the inbound token mode's
    one-way hash — CollHive must send/sign with it on every future delivery),
    and returns it exactly once via ``delivery_webhook_secret`` (plus
    ``delivery_webhook_auth_type``/``delivery_webhook_signature_header``) —
    NULL on every later get/list (no rotation endpoint yet). A non-webhook
    delivery block ignores ``delivery_target_url`` entirely.
    """
    with _translate_service_errors():
        return await svc.create_automation(user_id, body)


# ---------------------------------------------------------------------------
# GET /api/automations
# ---------------------------------------------------------------------------


@router.get("", response_model=list[AutomationOut])
async def list_automations(
    user_id: CallerId,
) -> list[AutomationOut]:
    """Return the current user's automations, newest first."""
    with _translate_service_errors():
        return await svc.list_automations(user_id)


# ---------------------------------------------------------------------------
# GET /api/automations/deliveries
# ---------------------------------------------------------------------------
#
# Registered ahead of GET /{automation_id} below — a UUID path param would
# never match the literal "deliveries" segment anyway, but keeping every
# static route ahead of the catch-all is the convention this router already
# follows for /blocks and /blueprints above.


@router.get("/deliveries", response_model=list[AutomationDeliveryOut])
async def list_deliveries(
    user_id: CallerId,
    limit: Annotated[
        int, Query(ge=1, le=AUTOMATION_DELIVERIES_MAX_LIMIT)
    ] = AUTOMATION_DELIVERIES_DEFAULT_LIMIT,
) -> list[AutomationDeliveryOut]:
    """The caller's own chat-bound run deliveries, newest first — feeds the
    chat's delivery-thread strip (the sidebar's Deliveries section was
    removed). See
    ``backend.services.automation_deliveries.list_recent_deliveries`` for
    the ownership boundary and the per-row shape.
    """
    with _translate_service_errors():
        return await deliveries_svc.list_recent_deliveries(user_id, limit=limit)


# ---------------------------------------------------------------------------
# GET /api/automations/{id}
# ---------------------------------------------------------------------------


@router.get("/{automation_id}/personal-skills", response_model=list[AutomationPersonalSkillOption])
async def list_personal_skill_options(
    automation_id: UUID,
    user_id: CallerId,
) -> list[AutomationPersonalSkillOption]:
    """The builder's "Your skills" group: the
    caller's own enabled personal skills taught on this automation's
    persona. Never lists another user's skill; 404 if the automation is not
    the caller's own."""
    with _translate_service_errors():
        return await svc.list_personal_skill_options(user_id, automation_id)


@router.get("/{automation_id}/steps/{step_id}/tool-approvals", response_model=StepToolAsksOut)
async def get_step_tool_approvals(
    automation_id: UUID, step_id: UUID, user_id: CallerId
) -> StepToolAsksOut:
    """The tools of one step of the caller's OWN automation that ask before running
    and which of them they approved for it. The builder asks the owner
    to approve them when a step is added or edited; an unattended run refuses a tool
    that asks unless it is approved here. 404 if the automation is not the caller's."""
    with _translate_service_errors():
        return await approvals_svc.step_tool_asks(user_id, automation_id, step_id)


@router.put("/{automation_id}/steps/{step_id}/tool-approvals", response_model=StepToolAsksOut)
async def put_step_tool_approvals(
    automation_id: UUID, step_id: UUID, body: StepToolApprovalsIn, user_id: CallerId
) -> StepToolAsksOut:
    """Approve exactly these tools for the step (ed): the whole set.
    422 for a tool that is not one of the step's tools that ask."""
    with _translate_service_errors():
        return await approvals_svc.set_step_tool_approvals(user_id, automation_id, step_id, body)


@router.get("/{automation_id}", response_model=AutomationOut)
async def get_automation(
    automation_id: UUID,
    user_id: CallerId,
) -> AutomationOut:
    """Return a single automation owned by the current user (404 if not owned)."""
    with _translate_service_errors():
        return await svc.get_automation(user_id, automation_id)


# ---------------------------------------------------------------------------
# GET /api/automations/{id}/runs — run history
# ---------------------------------------------------------------------------


@router.get("/{automation_id}/runs", response_model=list[AutomationRunOut])
async def list_automation_runs(
    automation_id: UUID,
    user_id: CallerId,
    limit: Annotated[
        int, Query(ge=1, le=AUTOMATION_RUN_HISTORY_MAX_LIMIT)
    ] = AUTOMATION_RUN_HISTORY_DEFAULT_LIMIT,
) -> list[AutomationRunOut]:
    """The caller's own run history for this automation's instance, newest
    first — backs the automation instance view's "Recent runs" table. Works
    identically for the caller's own private automation or their own
    instance of a shared blueprint — see
    ``backend.services.automations.list_automation_runs`` for why this read
    is not restricted to one or the other the way the mutating
    ``/blueprints/{id}/instance*`` routes are.

    404 when the automation does not exist or the caller has no instance
    of it (indistinguishable, same posture as every other read here).
    """
    with _translate_service_errors():
        return await svc.list_automation_runs(user_id, automation_id, limit=limit)


# ---------------------------------------------------------------------------
# POST /api/automations/{id}/webhook/rotate — secret rotation
# ---------------------------------------------------------------------------


@router.post("/{automation_id}/webhook/rotate", response_model=AutomationOut)
async def rotate_webhook_secret(
    automation_id: UUID,
    user_id: CallerId,
    step_id: Annotated[
        UUID | None,
        Query(
            description=(
                "Which trigger/webhook step's credential to rotate — issue "
                "REQUIRED when this automation owns "
                "more than one (409 naming every candidate in the response "
                "body's step_ids); optional (rotates the sole one) when it "
                "owns exactly one. Accepts either a real step id, or — the "
                "only value ever accepted for a legacy credential that "
                "predates per-step ids (its own webhooks[].step_id is "
                "null) — that credential's own row id, exactly as the "
                "409's step_ids listed it."
            )
        ),
    ] = None,
) -> AutomationOut:
    """Replace ONE of a webhook automation's secrets IN PLACE (extended to a per-step ``step_id``
    param, for a private automation declaring more than one ``trigger/webhook`` step via
    ``PUT /{id}/graph``).

    Same ``webhook_id``/URL, same ``auth_type``/``signature_header`` — only
    the secret changes. **Hard cutover**: the moment this commits, the OLD
    secret is dead (a caller still presenting it gets 401 at the inbound
    endpoint) — there is no dual-secret grace period.

    Ownership-enforced like every other endpoint here (404 for another
    user's automation). A scheduled automation (no ``automation_trigger_webhooks``
    row at all) has nothing to rotate → 409 Conflict. Owning more than one
    webhook credential with *step_id* omitted is ALSO 409 (naming every
    candidate step id in the response body's ``step_ids``) — the earlier
    single-row behaviour is preserved verbatim when there is exactly one.
    400 when *step_id* is given but doesn't name one of this automation's
    own webhook credentials.

    The new secret is minted fresh (``mint_webhook()`` — a wrapper doesn't
    exist for "just the secret half", so this reuses the same
    ``(webhook_id, secret)`` generator and discards the unused id) and
    stored via a SINGLE UPDATE statement per auth mode, touching only the
    secret column for that mode — ``ck_automation_trigger_webhooks_auth_shape`` is
    evaluated per-statement, so a single-column update can never leave the
    row in a shape that violates it:
      token — ``secret_hash`` replaced (hashed, never the plaintext).
      hmac  — ``encrypted_secret`` replaced via a raw-SQL
              ``pgp_sym_encrypt`` (mirrors ``create_automation``'s hmac
              branch — the ORM has no way to call a pgcrypto function).
    Neither branch touches ``encrypted_secret``/``secret_hash`` of the
    OTHER mode, ``auth_type``, or ``signature_header``.

    The new plaintext secret is returned EXACTLY ONCE in this response, on
    the rotated entry of ``AutomationOut.webhooks`` — same one-time-reveal
    contract as ``create_automation`` — and is never logged.
    """
    with _translate_service_errors():
        return await webhooks_svc.rotate_webhook_secret(user_id, automation_id, step_id)


# ---------------------------------------------------------------------------
# POST /api/automations/{id}/run — "Run now"
# ---------------------------------------------------------------------------


@router.post(
    "/{automation_id}/run",
    response_model=AutomationRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def run_automation_now(
    automation_id: UUID,
    user_id: CallerId,
    session_factory: Annotated[SessionFactory, Depends(get_manual_run_session_factory)],
    body: AutomationRunRequest | None = None,
) -> AutomationRunResponse:
    """Trigger an immediate run of an automation, independent of its schedule.

    Ownership-enforced like every other endpoint here (404 for another user's
    automation). Runnable regardless of ``enabled``/``status`` — explicit user
    intent beats stored state: a disabled, error, or paused_reconsent
    automation can still be run manually (that's how you test a fix; a
    successful run of an 'error' automation clears it — see runner.py).

    Does NOT touch ``next_run_at`` — the schedule/cadence is untouched by a
    manual run; only ``last_run_at`` moves, because it did run.

    Multi-trigger disambiguation: the DAG executor needs to know which trigger step
    roots a manual run. ``body.trigger_step_id`` lets the caller name one explicitly
    — validated HERE, synchronously (belongs to this automation AND
    ``role=trigger``, else 422) before ever starting a run, because the
    actual run executes in a detached background task (202 is already on
    the wire by the time it runs), so a validation failure raised deep
    inside that task can never turn into this response. Omitted
    ``trigger_step_id`` on a multi-trigger automation is still a defensive
    400 (ambiguous, no disambiguation supplied) rather than a silent pick of
    one. Unreachable today in practice via a real UI (``create_automation``
    always builds exactly one trigger step; multi-trigger *authoring*
    doesn't exist yet) — this exists so the write API doesn't need a
    later body-param addition once it does.

    202 Accepted: the run (LLM + tool calls, can take tens of seconds) executes
    in the background — see backend/automations/manual_run.py. A run already
    in flight for this automation (a scheduler tick or another manual click)
    → 409 Conflict; this endpoint never queues a second run.
    """
    trigger_step_id = body.trigger_step_id if body is not None else None

    with _translate_service_errors():
        await svc.precheck_manual_run(user_id, automation_id, trigger_step_id)

    # start_manual_run now raises
    # InternalStateError (translated to 500 by _translate_service_errors,
    # same mapping every other automations service uses) for a genuinely
    # missing automation_instances row — that is NOT the same condition as
    # `not started` below, which after this fix can only ever mean "the
    # advisory lock is already held elsewhere" (a real, transient 409).
    with _translate_service_errors():
        started = await start_manual_run(
            automation_id, session_factory=session_factory, trigger_step_id=trigger_step_id
        )
    if not started:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This automation is already running.",
        )

    return AutomationRunResponse(automation_id=automation_id, status="started")


# ---------------------------------------------------------------------------
# POST /api/automations/{id}/runs/{run_id}/retry | /continue — redo a FAILED
# run
# ---------------------------------------------------------------------------


async def _start_rerun(
    automation_id: UUID,
    run_id: UUID,
    user_id: UUID,
    session_factory: SessionFactory,
    kind: str,
) -> AutomationRunResponse:
    """Plan (owner-only, structured 409 refusals) and start a Retry or
    Continue of a failed run as a new, linked run — through the same
    ``start_manual_run`` as Run now: ``RUN_CONCURRENCY_LIMIT`` (429) and the
    per-instance lock (409 "already running")."""
    with _translate_service_errors():
        plan = await run_actions_svc.plan_rerun(user_id, automation_id, run_id, kind)
    with _translate_service_errors():
        started = await start_manual_run(automation_id, session_factory=session_factory, rerun=plan)
    if not started:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"code": "rerun_run_active", "message": "This automation is already running."},
        )
    return AutomationRunResponse(automation_id=automation_id, status="started")


@router.post(
    "/{automation_id}/runs/{run_id}/retry",
    response_model=AutomationRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_automation_run(
    automation_id: UUID,
    run_id: UUID,
    user_id: CallerId,
    session_factory: Annotated[SessionFactory, Depends(get_manual_run_session_factory)],
) -> AutomationRunResponse:
    """↻ Retry a failed run: a NEW run of the automation as it is now, with
    the failed run's original input (a webhook request is replayed from its
    encrypted store), linked to it (``retry_of_run_id``). The client asks first
    when the run already wrote (``wrote`` on the run). Owner only (404
    otherwise). 409 with ``{"code", "message"}``: ``rerun_not_allowed``,
    ``rerun_expired`` (older than 7 days), ``rerun_state_unreadable``, or
    ``rerun_run_active`` (the automation is running); 429 at the concurrency
    limit. 202: the run executes in the background."""
    return await _start_rerun(automation_id, run_id, user_id, session_factory, RERUN_RETRY)


@router.post(
    "/{automation_id}/runs/{run_id}/continue",
    response_model=AutomationRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def continue_automation_run(
    automation_id: UUID,
    run_id: UUID,
    user_id: CallerId,
    session_factory: Annotated[SessionFactory, Depends(get_manual_run_session_factory)],
) -> AutomationRunResponse:
    """Continue a failed run: a NEW run, linked to it (``continue_of_run_id``),
    that keeps the steps which finished (their stored outputs; nothing is run
    or delivered again), resumes the failed AI step from its stored tool calls
    (none dispatched again) and runs the rest of the graph. Offered only while
    the graph was not edited since the failed run (409 ``rerun_graph_edited``
    after); the other refusals are Retry's. Owner only."""
    return await _start_rerun(automation_id, run_id, user_id, session_factory, RERUN_CONTINUE)


# ---------------------------------------------------------------------------
# POST /api/automations/{id}/resume — recover from status='error' (Part C)
# ---------------------------------------------------------------------------


@router.post("/{automation_id}/resume", response_model=AutomationOut)
async def resume_automation(
    automation_id: UUID,
    user_id: CallerId,
) -> AutomationOut:
    """Explicitly resume an automation stuck in ``status='error'``.

    Recovering from an error previously required either a successful "Run now"
    (clears status but never restores ``next_run_at``) or a
    disable/enable round-trip (the only path that restores both). Resume is
    the single obvious action that does both at once: sets ``status=active``,
    recomputes ``next_run_at`` from the automation's existing trigger-step
    params (the same computation ``update_automation``'s enable-path and
    ``create_automation`` use), and clears ``last_error``.

    Ownership-enforced like every other endpoint here (404 for another user's
    automation). Valid only when ``status == 'error'`` — any other status is
    a 409 Conflict: 'active' is already running, 'paused_reconsent' needs
    re-consent (not a schedule recompute), and 'disabled' needs an explicit
    re-enable since the owner turned it off on purpose.
    """
    with _translate_service_errors():
        return await svc.resume_automation(user_id, automation_id)


# ---------------------------------------------------------------------------
# PATCH /api/automations/{id}
# ---------------------------------------------------------------------------


@router.patch("/{automation_id}", response_model=AutomationOut)
async def update_automation(
    automation_id: UUID,
    body: AutomationUpdate,
    user_id: CallerId,
) -> AutomationOut:
    """Partially update an automation owned by the current user.

    - ``enabled=True``  on a paused/disabled automation → sets status=active
                         and recomputes next_run_at from the existing schedule.
    - ``enabled=False`` → sets status=disabled, clears next_run_at.
    - ``schedule``      → updates the trigger step's params and recomputes next_run_at.
    - ``action_params`` → updates the first action step's params.
    - ``display_name``  → renames.
    """
    with _translate_service_errors():
        return await svc.update_automation(user_id, automation_id, body)


# ---------------------------------------------------------------------------
# PUT /api/automations/{id}/graph — whole-graph save
# ---------------------------------------------------------------------------


@router.put(
    "/{automation_id}/graph",
    response_model=AutomationOut,
    responses={422: {"model": GraphValidationErrorResponse}},
)
async def save_automation_graph(
    automation_id: UUID,
    body: AutomationGraphSave,
    user_id: CallerId,
) -> AutomationOut:
    """Whole-graph save — the composer's single write chokepoint.

    Ownership-enforced like every other endpoint here (404 for another
    user's automation). Optimistic concurrency: ``body.version`` must equal
    the automation's current ``updated_at`` (as returned by the last
    GET/PUT response) or this is a 409 Conflict — nothing is written.

    The version check is made ATOMIC by loading the automation row with
    ``SELECT ... FOR UPDATE`` (``load_automation_owned_by(...,
    with_for_update=True)`` in ``backend/services/_automations_shared.py``). A plain
    read-then-compare here is a classic TOCTOU race: two overlapping PUTs
    both carrying the (currently correct) version can both read the same
    pre-save ``updated_at``, both pass the ``!=`` check, and both write —
    silently losing one save's edits (disjoint changes) or raising a raw
    ``UniqueViolationError`` 500 (overlapping ones), instead of a clean
    409. ``FOR UPDATE`` closes the window structurally: it takes a
    row-level lock on THIS automation for the rest of the transaction, so
    a second concurrent save's own ``SELECT ... FOR UPDATE`` blocks until
    the first commits — by which point ``updated_at`` has already
    advanced, so the second transaction's version check correctly 409s.
    No other caller of ``load_automation_owned_by`` passes
    ``with_for_update`` — none of them do a subsequent conditional write
    gated on a value read earlier in the same request.

    The row lock is NOT taken until AFTER any NEW delivery/webhook step's
    ``target_url`` has already been SSRF-validated: ``validate_delivery_url`` does an untimed DNS
    resolution, and holding an exclusive row lock across that would
    serialize every concurrent save of THIS automation against however long
    that resolution takes. Ownership is still checked first, via a plain
    (unlocked) ``load_automation_owned_by`` read — same 404 behaviour as
    before — whose steps are used ONLY to classify which payload steps are
    NEW (``_new_delivery_webhook_targets``/``_prevalidate_delivery_webhook_urls``
    in ``backend/services/automation_graph.py``);
    the automation is then loaded a SECOND time, this time WITH
    ``with_for_update=True``, for the actual version check and write. That
    second ``db.get(..., with_for_update=True)`` always re-issues the query
    and re-acquires the lock even though the row is already in this
    session's identity map from the first read — SQLAlchemy's ``Session.get``
    only takes the identity-map shortcut when no ``with_for_update`` is
    requested — so this IS a real re-acquire, not a stale no-op. That alone
    is not enough, though: without ``populate_existing=True``
    on that second call, ``Session.get`` still hands back the SAME Python
    object the first, unlocked read returned, with its ``updated_at`` still
    holding the PRE-LOCK value — so the ``!=`` check below would compare
    against stale data even though the lock genuinely serialized the
    writers, silently undoing the version check (verified: two overlapping saves both
    commit 200 and one edit vanishes with no 409). ``load_automation_owned_by``
    (in ``backend/services/_automations_shared.py``) passes
    ``populate_existing=with_for_update``, so this locked reload forces
    SQLAlchemy to overwrite the cached instance's attributes from THIS
    query's result — that is what makes the subsequent
    ``updated_at != body.version`` check genuinely atomic. Everything else
    keeps the original lock ordering: structural
    validation (``validate_graph``), collision checks
    (``_pk_collision_issues`` in ``backend/services/automation_graph.py``),
    and the write itself all still happen AFTER
    the lock is held.

    Validates the ENTIRE candidate graph before writing anything:
    ``backend.automations.graph_validation.validate_graph`` (structural
    rules — reachability, cycles, output_key, condition/for_each shape,
    reference validation) plus endpoint-only checks that need the
    automation's stored state or a DB existence check the pure validator
    can't make on its own (block_id-swap "identity abuse",
    at-most-one-new-webhook-trigger, a NEW step on a disabled block, a
    NEW step/path id colliding with another automation's row — see
    ``_identity_and_mint_issues``/``_pk_collision_issues``, both in
    ``backend/services/automation_graph.py``). Any issue ->
    422 with the full list (``GraphValidationIssue`` JSON objects),
    field-addressable so the composer can pin each one to a card/edge/path.

    Reconciliation (pinned semantics): payload steps carrying an existing id
    are UPDATEd in
    place (role/position/params/output_key/container_step_id — never
    block_id); id-less-to-the-automation ids are INSERTed as new steps
    (using the client-supplied id as the primary key — see
    ``GraphStepIn``'s docstring for why); stored steps absent from the
    payload are DELETEd. Edges and paths are recreated wholesale every save.
    Sidecars (webhook credential), the scheduler cursor, and the delivery
    conversation all key off a step's id, so they survive untouched for any
    step whose id survives the save. A save that ADDS one or more NEW
    webhook-trigger steps (no cap on this count
    any more) mints ONE sidecar EACH through the exact same path
    ``create_automation`` uses (``mint_trigger_webhook`` in
    ``backend/services/_automations_shared.py``) and this response returns
    one entry of ``AutomationOut.webhooks`` per newly-minted row (the
    one-time secret on each); removing a webhook-trigger step deletes its
    sidecar via CASCADE, independently of any other trigger step's own.
    Symmetrically (unaffected, as the earlier decision was scoped
    to inbound trigger webhooks only), a save that ADDS a new outbound
    ``delivery/webhook`` step — carrying ``delivery_webhook.target_url``
    (SSRF-validated) — mints ITS sidecar through ``mint_delivery_webhook``
    (in ``backend/services/_automations_shared.py``; the same path
    ``create_automation`` uses) and this response returns
    ``delivery_webhook_secret``/``delivery_webhook_auth_type``/
    ``delivery_webhook_signature_header`` exactly as that endpoint does,
    alongside the webhook-trigger fields above when both happen in the
    same save — still capped at one NEW delivery/webhook step per save. An
    EXISTING delivery/webhook (or webhook-trigger) step resaved (with or
    without the ``delivery_webhook`` field) keeps its sidecar untouched —
    the identity-preservation rule applies here exactly as it does to every
    other sidecar/cursor/conversation keyed off a surviving step id.

    After the write: every scheduled trigger step's ``next_run_at`` is
    recomputed from its (possibly new) params — same rule PATCH-enable/
    resume use — UNLESS the automation is not ``active`` (disabled / paused
    / error), in which case every trigger step's cursor is left/cleared to
    NULL (mirrors the disable path). The legacy ``PATCH … {schedule: …}``
    quick-edit path is untouched by this endpoint.
    """
    with _translate_service_errors():
        return await graph_svc.save_automation_graph(user_id, automation_id, body)


# ---------------------------------------------------------------------------
# POST /api/automations/{id}/graph/validate — read-only pre-save validation
# (the pinned thin Validate slice)
# ---------------------------------------------------------------------------


@router.post(
    "/{automation_id}/graph/validate",
    response_model=GraphValidateResponse,
)
async def validate_automation_graph(
    automation_id: UUID,
    body: AutomationGraphSave,
    user_id: CallerId,
) -> GraphValidateResponse:
    """Read-only "would this save?" check for a candidate graph payload —
    the composer's Validate button.

    Same request schema as ``save_automation_graph`` (``AutomationGraphSave``)
    so the composer can send its draft unchanged to either endpoint. Runs the
    EXACT SAME validation pipeline the save's pre-write checks do
    (``_compute_full_graph_issues`` in
    ``backend/services/automation_graph.py`` — see that function's
    docstring: it is
    the shared helper both this endpoint and ``save_automation_graph`` call,
    so the two responses cannot drift apart) and returns whatever it finds —
    but never writes anything, so there is nothing to roll back and no
    version to advance.

    ``body.version`` is present (same schema) but DELIBERATELY IGNORED — no
    ``updated_at`` comparison, never a 409. Optimistic-concurrency version
    checking exists to protect a WRITE from silently clobbering a concurrent
    one; a read-only validate has nothing to protect (it changes nothing)
    and no "reload and retry" workflow to gate. Callers may pass whatever
    version they currently have (typically the last-loaded one) — its value
    plays no role in the response.

    Ownership-enforced like every sibling route in this file (404 for
    another user's automation, identical to ``load_automation_owned_by``'s
    contract elsewhere). No row lock: ``save_automation_graph`` takes
    ``SELECT ... FOR UPDATE`` because it later performs a conditional WRITE
    gated on a value read earlier in the same request (the classic
    read-then-write race) — this endpoint never writes, so there is no
    later write for a concurrent save to race against, and an ordinary
    (unlocked) read is exactly as correct as a locked one would be here.

    ALWAYS 200 — ``issues`` (possibly empty) is reported in the response
    body, never surfaced as a 422. An empty ``issues`` list means this exact
    payload would save cleanly right now (mutations to blocks or other
    automations after this call could still change that answer by the time
    an actual Save is attempted — no lock is held, by design, see above).

    SSRF pre-validation runs FIRST, before any DB read ``save_automation_graph`` hoists
    ``validate_delivery_url`` (an untimed DNS resolution) to BEFORE it takes
    its row lock, so no concurrent saver is serialized behind the DNS wait
    — but that hoist still runs after an initial unlocked read (needed to
    classify NEW-vs-existing steps for the write path). This endpoint takes
    no lock at all, so there is nothing for a hoist-relative-to-the-lock to
    protect; the actual issue here is subtler — without any
    hoist, the DNS wait happens *inside* the implicit transaction this
    session's first SELECT opens, holding a pool connection checked out and
    idle for however long resolution takes, on an endpoint any authenticated
    user can trigger repeatedly. Fixed by resolving candidate URLs straight
    off the raw payload (``_all_delivery_webhook_target_urls``, in
    ``backend/services/automation_graph.py`` — no
    existing-steps/blocks lookup, so no DB read is needed to compute it)
    before this function touches the database at all, then threading the
    cached results through ``_compute_full_graph_issues`` exactly as the
    save path's own ``delivery_url_results`` does. Necessary trade: this
    runs BEFORE the ownership check below, so a URL aimed at another user's
    (or a nonexistent) ``automation_id`` still gets DNS-resolved before its
    eventual 404 — accepted because the caller is already authenticated
    (``get_current_user_dual`` above) and ``validate_delivery_url`` performs
    only a DNS lookup + IP-range check, never an outbound connection, so
    this exposes no more than a resolution probe an authenticated user could
    already trigger via their OWN automation.
    """
    with _translate_service_errors():
        return await graph_svc.validate_automation_graph(user_id, automation_id, body)


# ---------------------------------------------------------------------------
# DELETE /api/automations/{id}
# ---------------------------------------------------------------------------


@router.delete("/{automation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_automation(
    automation_id: UUID,
    user_id: CallerId,
) -> None:
    """Delete an automation and all its steps (CASCADE).

    Returns 404 when the automation does not exist or is not owned by the
    current user.  Steps are deleted via the ORM cascade (all, delete-orphan).
    Returns 409 in the (today unreachable) case where another user's
    ``automation_instances`` row still references this blueprint — see ``svc.delete_automation``'s
    docstring.
    """
    with _translate_service_errors():
        await svc.delete_automation(user_id, automation_id)
