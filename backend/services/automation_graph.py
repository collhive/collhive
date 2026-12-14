"""Service layer for the automation whole-graph save + validate.

The composer's single write chokepoint
and its read-only "would this save?" twin, moved intact from
``backend/api/automations.py``. Kept in its OWN module (rather than fused
into ``services/automations.py``) because the blueprint/instance split
builds directly on the graph save — it is a distinct capability with its own
transaction shape, not another CRUD verb.

**The transaction boundary is ONE service function.** ``save_automation_graph``
owns the entire pinned sequence on a single session: pre-lock ownership read
+ SSRF pre-validation of candidate delivery URLs (a DNS
resolution must not run under the row lock), then the ``SELECT ... FOR
UPDATE`` re-load, the atomic ``version`` check (409 via ``ConflictError``),
the FULL candidate validation (``GraphValidationFailedError`` carrying the
field-addressable issue list -> the codegen-declared 422 shape), the
reconciliation by step identity (surviving ids updated in place so
sidecars/cursors/delivery conversations survive; edges + paths recreated
wholesale; one new inbound webhook sidecar minted per NEW trigger/webhook
step — no cap, and at most one new outbound webhook sidecar,
through the SAME mint helpers ``create_automation`` uses),
the scheduler-cursor recompute, and the commit. Splitting any of that across
callers would reopen the exact TOCTOU race the version check closed.

Domain errors only: ``NotFoundError`` -> 404, ``ConflictError`` (stale
version) -> 409, ``GraphValidationFailedError`` -> 422 with the issues list
as the response ``detail``.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.automations.delivery_webhook import InvalidDeliveryUrlError, validate_delivery_url
from backend.automations.graph_runner import effective_trigger_params
from backend.automations.graph_validation import validate_graph
from backend.constants import AUTOMATION_PATH_COLOR_PALETTE
from backend.db.constants import (
    PERSONAL_SKILL_BLOCK_ID,
    AutomationBlockKind,
    AutomationBlockSubtype,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    AutomationBlock,
    AutomationEdge,
    AutomationInstanceStep,
    AutomationPath,
    AutomationStep,
)
from backend.rbac.enforce import check_skill_dispatchable
from backend.schemas.automations import (
    AutomationGraphSave,
    AutomationOut,
    GraphPathIn,
    GraphStepIn,
    GraphValidateResponse,
    GraphValidationIssue,
)
from backend.services import automation_tool_approvals as approvals_svc
from backend.services._automations_shared import (
    automation_out,
    blocked_write_tools_by_block,
    compute_next_run_at,
    load_automation_owned_by,
    load_automation_with_graph,
    load_own_instance,
    load_own_instance_steps,
    load_steps,
    load_webhook_credentials,
    mint_delivery_webhook,
    mint_trigger_webhook,
    own_persona_info,
    sync_instance_step_params,
    with_secrets,
)
from backend.services._own_automation_steps import ensure_personal_skill_block, own_step_issues
from backend.services._session import session
from backend.services.errors import ConflictError, InternalStateError, ServiceError


class GraphValidationFailedError(ServiceError):
    """A candidate graph payload failed the pre-write validation pipeline.

    ``issues`` is the full ``GraphValidationIssue`` list — field-addressable
    so the composer can pin each one to a card/edge/path. The REST adapter
    translates this to the codegen-declared 422 envelope
    (``GraphValidationErrorResponse``: the issues, JSON-dumped, as the
    response ``detail``); a non-HTTP caller can consume ``issues`` directly.
    """

    def __init__(self, issues: list[GraphValidationIssue]) -> None:
        super().__init__(f"Graph validation failed with {len(issues)} issue(s).")
        self.issues = issues


async def _identity_and_mint_issues(
    payload_steps: list[GraphStepIn],
    existing_steps: dict[UUID, AutomationStep],
    blocks_by_id: dict[UUID, AutomationBlock],
    user_id: UUID | None,
    db: AsyncSession,
    *,
    delivery_url_results: dict[UUID, InvalidDeliveryUrlError | None] | None = None,
) -> tuple[list[GraphValidationIssue], list[UUID], list[UUID]]:
    """Endpoint-level checks ``backend.automations.graph_validation.validate_graph``
    cannot make on its own — both need the automation's CURRENTLY STORED
    steps, which that pure candidate-only validator never sees:

      - ``block_id`` changing on an existing step id — the pinned
        reconciliation semantics call this "identity abuse": delete the step
        and add a new one instead of swapping what an id refers to (a swap
        would silently repoint sidecars/cursors/conversations that key off
        that same id onto a completely different block).
      - **(retired — the maintainer's decision).** An earlier rule used to cap a single save at
        introducing at most one NEW webhook-trigger step (rejecting the
        save with ``too_many_new_webhook_triggers`` otherwise) because the
        response only ever had room for ONE inbound sidecar (the old
        singular ``AutomationOut.webhook_url``/``webhook_secret`` fields,
        since retired). Now that the response carries a
        list (``AutomationOut.webhooks`` — one entry per newly-minted
        row), there is no reason left to reject a save that adds more
        than one — every new
        webhook-trigger step in the payload is returned in
        ``new_webhook_trigger_ids`` and minted by the caller. The OUTBOUND
        ``delivery/webhook`` cap immediately below is UNCHANGED: the
        decision covered inbound trigger webhooks only.
      - more than one NEW outbound ``delivery/webhook`` step in a single save
        (the OUTBOUND mirror of the inbound cap: the
        response has a single ``delivery_webhook_secret``/`*_auth_type`/
        `*_signature_header`` triple, so at most one new delivery/webhook
        step can be minted per save, same reason as the trigger side).
      - a NEW ``delivery/webhook`` step's target URL: REQUIRED (missing ->
        ``invalid_delivery_target_url``) and SSRF-validated via the SAME
        ``validate_delivery_url`` ``create_automation`` uses (rejection ->
        the same code, field-addressable to this step).
        As of the delivery-URL pre-validation, this check's
        DNS resolution normally runs BEFORE ``save_automation_graph`` takes
        its row lock — see ``delivery_url_results`` below and that
        function's docstring — this function still does the validation
        itself (awaiting ``validate_delivery_url``) as a fallback for any
        step the pre-lock pass didn't already cover.
      - a NEW step referencing a DISABLED admin block —
        ``create_automation``'s block-resolution helpers all already reject
        a disabled block for a brand new automation (compose refuses it); a
        graph save must refuse it too for a brand new STEP, for the same
        reason. Scoped to new steps ONLY — a previously-saved step whose
        block an admin disables afterwards must stay re-saveable (e.g.
        editing an unrelated step in the same automation), so this never
        looks at ``existing`` steps at all.
      - a NEW step referencing a block whose ``required_skill_id`` *user_id*
        cannot dispatch (the graph-save mirror of the
        create-time fix, same ``check_skill_dispatchable`` call
        ``get_trigger_block_by_id``/``get_delivery_block_by_id``/
        ``get_action_block`` in ``_automations_shared.py`` already make for
        ``POST /api/automations`` — reused directly here rather than
        reimplemented). Scoped to NEW steps ONLY, identical carve-out to
        ``block_disabled`` immediately above — a previously-saved step
        whose block's ``required_skill_id`` becomes undispatchable for this
        user afterwards (a role's grant is revoked, say) must stay
        re-saveable. **Deliberately a no-op when ``user_id`` is ``None``**
        — the admin-blueprint-authoring call shape
        (``save_blueprint_graph``/``validate_blueprint_graph``, via
        ``validate_automation_graph``'s own ``user_id=None`` path): an
        admin's catalogue is every block, so there is nothing here for this
        rule to hide.

    An EXISTING delivery/webhook (or webhook-trigger) step is untouched by
    any of this — the ``existing is not None`` branch below ``continue``s
    before any of these checks run, so a stored step resaved without (or
    with) a ``delivery_webhook`` payload field keeps its sidecar exactly as
    stored (identity preservation, same as the inbound trigger-webhook case).

    Async because SSRF validation (``validate_delivery_url``)
    does a DNS resolution — the one I/O this otherwise-pure function performs.

    Returns ``(issues, new_webhook_trigger_step_ids, new_delivery_webhook_step_ids)``
    — the second/third elements let the caller mint the respective
    credential(s) (once *issues* is empty) without recomputing new-vs-
    existing membership again. The SECOND element
    (``new_webhook_trigger_step_ids``) may hold more than one id — the
    caller mints one row per id; the THIRD (outbound delivery-webhook) is
    still capped at one, per the retired-decision note above.

    ``delivery_url_results`` (added with the delivery-URL checks): an
    optional ``{step_id: InvalidDeliveryUrlError | None}`` map of results
    ``save_automation_graph`` already computed BEFORE this call (and before
    it took the automation's row lock) via ``_prevalidate_delivery_webhook_urls``.
    A step id present in this map is NOT re-validated here — its cached
    result (``None`` = passed, an error = failed) is used directly. A step
    id absent from the map (not covered by the pre-lock pass — e.g. a
    step's new-vs-existing classification changed between that unlocked
    pre-check and this function's authoritative, now-locked, *existing_steps*
    — a benign race, see the caller's docstring) falls back to validating it
    here, as it did before the pre-lock check existed.
    """
    issues: list[GraphValidationIssue] = []
    new_webhook_trigger_ids: list[UUID] = []
    new_delivery_webhook_ids: list[UUID] = []
    delivery_url_results = delivery_url_results or {}

    for step in payload_steps:
        existing = existing_steps.get(step.id)
        if existing is not None:
            if existing.block_id != step.block_id:
                issues.append(
                    GraphValidationIssue(
                        code="block_id_changed",
                        message=(
                            "An existing step's block_id cannot change in place — "
                            "delete this step and add a new one instead."
                        ),
                        step_id=step.id,
                    )
                )
            continue

        block = blocks_by_id.get(step.block_id)
        if block is None:
            continue  # validate_graph's own "unknown_block" issue covers this
        if not block.enabled:
            issues.append(
                GraphValidationIssue(
                    code="block_disabled",
                    message=(
                        "This step's block has been disabled by an admin — a NEW step "
                        "cannot be added from a disabled block. (An existing step whose "
                        "block was disabled after it was added may still be re-saved.)"
                    ),
                    step_id=step.id,
                )
            )
            continue
        # Same catalogue-visibility rule POST /api/automations
        # already enforces — a NEW step must not be addable from a
        # block hidden from the caller's own catalogue. `user_id is None`
        # is the admin-blueprint call shape (see this function's docstring)
        # and is deliberately exempt — an admin's catalogue is every block.
        if (
            user_id is not None
            and block.required_skill_id is not None
            and not await check_skill_dispatchable(user_id, block.required_skill_id, db)
        ):
            issues.append(
                GraphValidationIssue(
                    code="block_not_dispatchable",
                    message=(
                        "This step's block requires a skill none of your personas offers, or "
                        "one your security profile does not allow — a "
                        "NEW step cannot be added from a block hidden from your catalogue. "
                        "(An existing step referencing this block may still be re-saved.)"
                    ),
                    step_id=step.id,
                )
            )
            continue
        if (
            step.role == StepRole.TRIGGER
            and block.kind == AutomationBlockKind.TRIGGER
            and block.subtype == AutomationBlockSubtype.WEBHOOK
        ):
            new_webhook_trigger_ids.append(step.id)
        elif (
            step.role == StepRole.DELIVERY
            and block.kind == AutomationBlockKind.DELIVERY
            and block.subtype == AutomationBlockSubtype.WEBHOOK
        ):
            target_url = step.delivery_webhook.target_url if step.delivery_webhook else None
            if not target_url:
                issues.append(
                    GraphValidationIssue(
                        code="invalid_delivery_target_url",
                        message=(
                            "A new outbound delivery/webhook step must set "
                            "delivery_webhook.target_url."
                        ),
                        step_id=step.id,
                    )
                )
            elif step.id in delivery_url_results:
                # Already validated before the row lock was taken (the delivery
                # URL check) — reuse that result instead of re-resolving under lock.
                cached_error = delivery_url_results[step.id]
                if cached_error is not None:
                    issues.append(
                        GraphValidationIssue(
                            code="invalid_delivery_target_url",
                            message=str(cached_error),
                            step_id=step.id,
                        )
                    )
                else:
                    new_delivery_webhook_ids.append(step.id)
            else:
                try:
                    await validate_delivery_url(target_url)
                except InvalidDeliveryUrlError as exc:
                    issues.append(
                        GraphValidationIssue(
                            code="invalid_delivery_target_url",
                            message=str(exc),
                            step_id=step.id,
                        )
                    )
                else:
                    new_delivery_webhook_ids.append(step.id)

    # The maintainer's decision: the
    # historical "at most one NEW webhook-trigger step per save" cap
    # (`too_many_new_webhook_triggers`) is retired — see this function's
    # own docstring. The outbound delivery-webhook cap immediately below
    # is UNCHANGED; the decision was scoped to inbound trigger webhooks
    # only (`AutomationOut` still has room for only one NEW
    # delivery_webhook_secret per response).
    if len(new_delivery_webhook_ids) > 1:
        for step_id in new_delivery_webhook_ids:
            issues.append(
                GraphValidationIssue(
                    code="too_many_new_delivery_webhooks",
                    message=(
                        "A single graph save can mint at most one new outbound "
                        "delivery-webhook credential — split additional delivery/webhook "
                        "steps into a follow-up save."
                    ),
                    step_id=step_id,
                )
            )
        new_delivery_webhook_ids = []

    return issues, new_webhook_trigger_ids, new_delivery_webhook_ids


async def _pk_collision_issues(
    payload_steps: list[GraphStepIn],
    payload_paths: list[GraphPathIn],
    existing_steps: dict[UUID, AutomationStep],
    automation_id: UUID,
    db: AsyncSession,
) -> list[GraphValidationIssue]:
    """Endpoint-level check: a client-supplied id for a
    NEW step, or an ``id`` on a path, must not already be the primary key of
    a row belonging to a DIFFERENT automation. Left unchecked, either shape
    reaches the DB as a raw ``UniqueViolationError`` -> 500 instead of a
    clean 422 — no hijack is possible in either case (the PK constraint
    protects the other row from ever being overwritten), this is purely a
    response-code correctness fix.

    Steps: only ids the payload proposes as NEW (absent from THIS
    automation's own currently-stored steps, i.e. not a key of
    *existing_steps*) can possibly collide — an id already among
    *existing_steps* names one of this automation's own rows and is always
    safe to keep as-is.

    Paths: EVERY path in a whole-graph save is a fresh INSERT — this
    automation's own stored paths are deleted wholesale before any new path
    is written (see ``save_automation_graph``, reconciliation step 1) — so a
    client resubmitting the SAME path id(s) a prior GET/PUT of THIS SAME
    automation handed back (the ordinary edit-and-resave case) is not a
    collision; excluded via ``AutomationPath.automation_id != automation_id``.
    A path id belonging to a DIFFERENT automation, however, has not been
    deleted by anything in this transaction and would still collide.
    """
    issues: list[GraphValidationIssue] = []

    new_step_ids = [s.id for s in payload_steps if s.id not in existing_steps]
    if new_step_ids:
        result = await db.execute(
            select(AutomationStep.id).where(AutomationStep.id.in_(new_step_ids))
        )
        for step_id in result.scalars().all():
            issues.append(
                GraphValidationIssue(
                    code="step_id_collision",
                    message=(
                        f"Step id {step_id} already belongs to a step on a different "
                        "automation — choose a different id for this new step."
                    ),
                    step_id=step_id,
                )
            )

    path_ids = [p.id for p in payload_paths if p.id is not None]
    if path_ids:
        result = await db.execute(
            select(AutomationPath.id).where(
                AutomationPath.id.in_(path_ids),
                AutomationPath.automation_id != automation_id,
            )
        )
        for path_id in result.scalars().all():
            issues.append(
                GraphValidationIssue(
                    code="path_id_collision",
                    message=(
                        f"Path id {path_id} already belongs to a path on a different "
                        "automation — omit the id (a fresh one is assigned automatically) "
                        "or choose a different one."
                    ),
                    path_id=path_id,
                )
            )

    return issues


async def _compute_full_graph_issues(
    body: AutomationGraphSave,
    existing_steps: dict[UUID, AutomationStep],
    blocks_by_id: dict[UUID, AutomationBlock],
    automation_id: UUID,
    user_id: UUID | None,
    db: AsyncSession,
    *,
    delivery_url_results: dict[UUID, InvalidDeliveryUrlError | None] | None = None,
    persona_id: UUID | None = None,
    report_stored: bool = True,
) -> tuple[list[GraphValidationIssue], list[UUID], list[UUID]]:
    """The FULL pre-write validation pipeline for a candidate graph payload —
    identity/mint checks + PK-collision checks + the pure structural
    validator, combined into ONE issues list.

    ``report_stored``: False on SAVE — a stored step's persona/
    deleted-skill issue is validate-only (see ``own_step_issues``).

    ``persona_id`` is the persona of an employee's OWN automation
    (``None`` for an admin blueprint): ``own_step_issues`` holds every skill
    step to it and refuses personal-skill steps that are not the caller's
    own, on this persona — see that function.

    ``user_id`` is threaded straight through to
    ``_identity_and_mint_issues`` for its catalogue-visibility check on NEW
    steps — ``None`` for the admin-blueprint call shape
    (``save_blueprint_graph``/``validate_blueprint_graph``), a real user id
    otherwise; see that function's own docstring.

    Shared so ``save_automation_graph`` (the write
    chokepoint) and ``validate_automation_graph`` (the read-only
    function) call the exact SAME function and therefore CANNOT drift apart
    — a rule added to either caller separately would eventually diverge from
    the other; a rule added HERE applies to both by construction. This is
    genuinely everything ``save_automation_graph`` checks before writing
    anything: ``_identity_and_mint_issues`` (block_id-swap "identity abuse",
    at-most-one-new-delivery-webhook (the equivalent
    webhook-TRIGGER cap was retired — see that function's own docstring),
    new-step-on-disabled-block, new-step-on-catalogue-hidden-block, delivery-webhook target URL
    requirement + SSRF validation),
    ``_pk_collision_issues`` (a new step/path id colliding with a row on a
    DIFFERENT automation), and ``validate_graph`` (the pure structural rules
    — reachability, cycles, output_key, condition/for_each shape,
    reference validation).

    Returns ``(issues, new_webhook_trigger_step_ids, new_delivery_webhook_step_ids)``
    — see ``_identity_and_mint_issues`` for what the second/third elements
    are for. ``validate_automation_graph`` discards them (it never mints
    anything); ``save_automation_graph`` uses them to know which sidecar(s)
    to mint once *issues* is empty.
    """
    (
        identity_issues,
        new_webhook_trigger_ids,
        new_delivery_webhook_ids,
    ) = await _identity_and_mint_issues(
        body.steps,
        existing_steps,
        blocks_by_id,
        user_id,
        db,
        delivery_url_results=delivery_url_results,
    )
    collision_issues = await _pk_collision_issues(
        body.steps, body.paths, existing_steps, automation_id, db
    )
    structural_issues = validate_graph(body.steps, body.edges, body.paths, blocks_by_id)
    persona_issues = await own_step_issues(
        db,
        user_id=user_id,
        persona_id=persona_id,
        payload_steps=body.steps,
        existing_steps=existing_steps,
        blocks_by_id=blocks_by_id,
        report_stored=report_stored,
    )
    issues = identity_issues + collision_issues + structural_issues + persona_issues
    return issues, new_webhook_trigger_ids, new_delivery_webhook_ids


def _new_delivery_webhook_targets(
    payload_steps: list[GraphStepIn],
    existing_step_ids: set[UUID],
    blocks_by_id: dict[UUID, AutomationBlock],
) -> dict[UUID, str]:
    """Step id -> ``delivery_webhook.target_url`` for every NEW
    delivery/webhook step in *payload_steps* that carries a target URL.

    Pure, no I/O — the same "is this step a NEW outbound delivery/webhook
    step" predicate ``_identity_and_mint_issues`` applies inline, factored
    out so ``save_automation_graph``'s pre-lock pass and that function's own
    (post-lock, authoritative) pass agree on exactly which steps this rule
    covers. "New" here means "absent
    from *existing_step_ids*", a plain id-membership check — see the
    caller's docstring for why that is safe to compute from an UNLOCKED
    read.
    """
    targets: dict[UUID, str] = {}
    for step in payload_steps:
        if step.id in existing_step_ids:
            continue
        block = blocks_by_id.get(step.block_id)
        if block is None:
            continue
        if not (
            step.role == StepRole.DELIVERY
            and block.kind == AutomationBlockKind.DELIVERY
            and block.subtype == AutomationBlockSubtype.WEBHOOK
        ):
            continue
        target_url = step.delivery_webhook.target_url if step.delivery_webhook else None
        if target_url:
            targets[step.id] = target_url
    return targets


def _all_delivery_webhook_target_urls(payload_steps: list[GraphStepIn]) -> dict[UUID, str]:
    """Step id -> ``delivery_webhook.target_url`` for EVERY step in
    *payload_steps* that carries one — no DB knowledge at all, unlike
    ``_new_delivery_webhook_targets`` above (which additionally filters to
    NEW steps whose block is actually kind=delivery/subtype=webhook, a
    classification that needs ``existing_steps``/``blocks_by_id``, i.e. a
    DB read).

    Used ONLY by ``validate_automation_graph`` to prevalidate candidate URLs BEFORE that function
    touches
    the database at all — see that function's docstring for why a coarser,
    DB-free filter is the right trade there. A superset of what
    ``_new_delivery_webhook_targets`` would return is harmless:
    ``_identity_and_mint_issues`` only ever *consults* the resulting
    ``delivery_url_results`` map for a step it has independently, and
    authoritatively, classified as a NEW delivery/webhook step — an extra
    entry for some other step (an existing step's untouched field, or one
    whose block turns out not to be delivery/webhook) is simply never read.
    """
    return {
        step.id: step.delivery_webhook.target_url
        for step in payload_steps
        if step.delivery_webhook and step.delivery_webhook.target_url
    }


async def _prevalidate_delivery_webhook_urls(
    targets: dict[UUID, str],
) -> dict[UUID, InvalidDeliveryUrlError | None]:
    """Runs the SSRF guard (``validate_delivery_url`` — a DNS resolution)
    for every candidate NEW delivery/webhook target URL in *targets*.

    Called by ``save_automation_graph`` BEFORE it takes the automation's
    ``FOR UPDATE`` row lock — this is
    pure input validation against the request body, it needs no lock, and
    on failure nothing was ever locked. Returns ``{step_id: None}`` for a
    URL that passed and ``{step_id: InvalidDeliveryUrlError}`` for one that
    failed; every key in *targets* is always present in the result (so a
    caller can distinguish "checked and passed" from "never checked").
    """
    results: dict[UUID, InvalidDeliveryUrlError | None] = {}
    for step_id, target_url in targets.items():
        try:
            await validate_delivery_url(target_url)
        except InvalidDeliveryUrlError as exc:
            results[step_id] = exc
        else:
            results[step_id] = None
    return results


async def save_automation_graph(
    user_id: UUID, automation_id: UUID, body: AutomationGraphSave
) -> AutomationOut:
    """Whole-graph save — the composer's single write chokepoint, one service function = one
    transaction.

    Ownership-enforced (``NotFoundError`` for another user's automation).
    Optimistic concurrency: ``body.version`` must equal the automation's
    current ``updated_at`` (as returned by the last GET/PUT response) or
    this raises ``ConflictError`` (409) — nothing is written.

    The version check is made ATOMIC by loading the automation row with
    ``SELECT ... FOR UPDATE`` (``load_automation_owned_by(...,
    with_for_update=True)``. A plain
    read-then-compare here is a classic TOCTOU race: two overlapping PUTs
    both carrying the (currently correct) version can both read the same
    pre-save ``updated_at``, both pass the ``!=`` check, and both write —
    silently losing one save's edits (disjoint changes) or raising a raw
    ``UniqueViolationError`` 500 (overlapping ones), instead of a clean
    409. ``FOR UPDATE`` closes the window structurally: it takes a
    row-level lock on THIS automation for the rest of the transaction, so
    a second concurrent save's own ``SELECT ... FOR UPDATE`` blocks until
    the first commits — by which point ``updated_at`` has already
    advanced, so the second transaction's version check correctly
    conflicts. No other caller of ``load_automation_owned_by`` passes
    ``with_for_update`` — none of them do a subsequent conditional write
    gated on a value read earlier in the same transaction.

    The row lock is NOT taken until AFTER any NEW delivery/webhook step's
    ``target_url`` has already been SSRF-validated: ``validate_delivery_url`` does an untimed DNS
    resolution, and holding an exclusive row lock across that would
    serialize every concurrent save of THIS automation against however long
    that resolution takes. Ownership is still checked first, via a plain
    (unlocked) ``load_automation_owned_by`` read — same 404 behaviour as
    before — whose steps are used ONLY to classify which payload steps are
    NEW (``_new_delivery_webhook_targets``/``_prevalidate_delivery_webhook_urls``);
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
    passes ``populate_existing=with_for_update``, so this locked reload
    forces SQLAlchemy to overwrite the cached instance's attributes from
    THIS query's result — that is what makes the subsequent
    ``updated_at != body.version`` check genuinely atomic. Dropping
    ``populate_existing`` in a future refactor would reintroduce this bug
    silently (no test failure without the concurrency test added for
    see ``test_automation_graph_save.py``). Everything else keeps
    the original lock ordering: structural
    validation (``validate_graph``), collision checks
    (``_pk_collision_issues``), and the write itself all still happen AFTER
    the lock is held.

    Validates the ENTIRE candidate graph before writing anything via
    ``_compute_full_graph_issues``; any issue -> ``GraphValidationFailedError``
    with the full ``GraphValidationIssue`` list, field-addressable so the
    composer can pin each one to a card/edge/path.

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
    webhook-trigger steps (several webhook-trigger steps are allowed, with no cap
    on this save-time count) mints ONE sidecar EACH through the exact same path
    ``create_automation`` uses (``mint_trigger_webhook``), and the returned
    ``AutomationOut.webhooks`` carries one entry per newly-minted row (the
    one-time secret on each); removing a webhook-trigger step deletes its
    sidecar via CASCADE, independently of any other trigger step's own.
    Symmetrically (UNCHANGED, which
    scoped its decision to inbound trigger webhooks only), a save that ADDS
    a new outbound ``delivery/webhook`` step — carrying
    ``delivery_webhook.target_url`` (SSRF-validated) — mints ITS sidecar
    through ``mint_delivery_webhook`` (the same path ``create_automation``
    uses) and the result returns ``delivery_webhook_secret``/
    ``delivery_webhook_auth_type``/``delivery_webhook_signature_header``
    exactly as that function does, alongside the webhook trigger fields
    above when both happen in the same save — still capped at one NEW
    delivery/webhook step per save. An EXISTING delivery/webhook (or
    webhook-trigger) step resaved (with or without the ``delivery_webhook``
    field) keeps its sidecar untouched — the identity-preservation rule
    applies here exactly as it does to every other sidecar/cursor/
    conversation keyed off a surviving step id.

    After the write: every scheduled trigger step's ``next_run_at`` is
    recomputed from its (possibly new) params — same rule PATCH-enable/
    resume use — UNLESS the automation is not ``active`` (disabled / paused
    / error), in which case every trigger step's cursor is left/cleared to
    NULL (mirrors the disable path). The legacy ``PATCH … {schedule: …}``
    quick-edit path is untouched by this function.

    Reconciliation keeps the caller's OWN
    ``automation_instance_steps`` rows in sync with every surviving/new/
    deleted blueprint step — a surviving step's params sync onto its
    existing instance-step row (reconciliation step 4), a new step gets a
    fresh instance-step row with the SAME params (step 5), and a deleted
    step's instance-step row cascades automatically (its own
    ``ON DELETE CASCADE`` on ``step_id`` — nothing to do on the delete
    side). The scheduler-cursor recompute (step 10) uses
    ``effective_trigger_params`` (``effective_step_params``'s schedule-
    healing sibling) and writes the instance-step's cursor —
    the ONLY copy since migration 0094 dropped the blueprint step's own
    ``next_run_at`` column. The overlay is a no-op in EFFECT for every
    private blueprint reachable today (the instance and blueprint params
    are always identical), but is the mechanism a later, genuinely shared
    blueprint needs already exercised here.
    """
    async with session() as db:
        # --- pre-lock: ownership check (unlocked) + SSRF pre-validation ----
        # See the docstring above for why this precedes the FOR
        # UPDATE load.
        precheck_automation = await load_automation_owned_by(automation_id, user_id, db)
        await load_steps(precheck_automation, db)
        existing_step_ids_precheck = {s.id for s in (precheck_automation.steps or [])}

        block_ids = {s.block_id for s in body.steps}
        blocks_by_id: dict[UUID, AutomationBlock] = {}
        if block_ids:
            if PERSONAL_SKILL_BLOCK_ID in block_ids:
                await ensure_personal_skill_block(db)
            blocks_result = await db.execute(
                select(AutomationBlock).where(AutomationBlock.id.in_(block_ids))
            )
            blocks_by_id = {b.id: b for b in blocks_result.scalars().all()}

        new_delivery_targets = _new_delivery_webhook_targets(
            body.steps, existing_step_ids_precheck, blocks_by_id
        )
        delivery_url_results = await _prevalidate_delivery_webhook_urls(new_delivery_targets)

        # --- re-load WITH the row lock for the authoritative version check --
        automation = await load_automation_owned_by(
            automation_id, user_id, db, with_for_update=True
        )
        await load_steps(automation, db)

        if automation.updated_at != body.version:
            raise ConflictError(
                "This automation changed since it was last loaded — reload and retry."
            )

        # The caller's own instance + its
        # existing instance-step rows, kept in sync with every write below
        # (surviving steps' params in reconciliation step 4, new steps'
        # instance-step rows in step 5, cursors in step 10). Loaded AFTER
        # the version check — instance state isn't part of the optimistic
        # concurrency guard (only `automation.updated_at` is), so there's no
        # need for this to participate in the pre-lock/locked two-phase load
        # above.
        instance = await load_own_instance(db, automation_id, user_id)
        if instance is None:
            raise InternalStateError("Automation has no instance — data integrity error.")
        instance_steps: dict[UUID, AutomationInstanceStep] = await load_own_instance_steps(
            db, instance.id
        )

        existing_steps: dict[UUID, AutomationStep] = {s.id: s for s in (automation.steps or [])}

        # --- validate the WHOLE candidate before writing anything ------
        # Shared with validate_automation_graph via
        # _compute_full_graph_issues — see that function's docstring for why
        # this is the ONE place either caller may add a validation rule.
        (
            issues,
            new_webhook_trigger_ids,
            new_delivery_webhook_ids,
        ) = await _compute_full_graph_issues(
            body,
            existing_steps,
            blocks_by_id,
            automation.id,
            user_id,
            db,
            delivery_url_results=delivery_url_results,
            persona_id=automation.persona_id,
            report_stored=False,
        )
        if issues:
            raise GraphValidationFailedError(issues)

        payload_by_id = {s.id: s for s in body.steps}

        # --- reconcile, all in this one transaction --------------------------
        # 1. Edges + paths are recreated wholesale. Delete the composite FK's
        #    CHILD side (edges) before its parent (paths) — an edge's
        #    (from_step_id, outcome_key) references automation_paths and has no
        #    ON DELETE behaviour of its own on that FK.
        await db.execute(
            sa_delete(AutomationEdge).where(AutomationEdge.automation_id == automation.id)
        )
        await db.execute(
            sa_delete(AutomationPath).where(AutomationPath.automation_id == automation.id)
        )

        # 2. Detach EVERY existing step's container_step_id + output_key up
        #    front, before any deletion or update — this is what makes step
        #    deletion safe regardless of containment ("unwrap the loop" needs no
        #    special rule per the pinned spec ONLY because a surviving body
        #    step's container_step_id is already NULL by the time its former
        #    loop step is deleted below, so the DB's ON DELETE CASCADE on
        #    container_step_id has nothing left to cascade onto it) and makes an
        #    output_key SWAP between two steps impossible to collide against
        #    UNIQUE(automation_id, output_key) (both go through NULL first).
        for step in existing_steps.values():
            step.container_step_id = None
            step.output_key = None
        await db.flush()

        # 3. Delete stored steps absent from the payload. Their own sidecars
        #    (automation_trigger_webhooks/automation_delivery_webhooks, keyed by
        #    step_id) cascade via the DB's ON DELETE CASCADE regardless of
        #    whether those relationships happen to be loaded. The same is true
        #    of a deleted for_each step's BODY (contained_steps, via
        #    container_step_id's own ON DELETE CASCADE) — but ONLY because
        #    `load_steps` above never loads `contained_steps`: with that relationship unloaded,
        #    SQLAlchemy's passive_deletes=True lets the DB cascade do the physical delete
        #    untouched. If `contained_steps` is ever eagerly loaded on an
        #    `automation` this function deletes a step from, the ORM would
        #    instead process that already-loaded collection itself on flush
        #    (see `AutomationStep.contained_steps`'s docstring) — re-verify the
        #    "unwrap a loop by dropping it from the payload" behaviour
        #    (test_add_for_each_with_body_then_unwrap) still holds before making
        #    that change.
        ids_to_delete = set(existing_steps) - set(payload_by_id)
        for step_id in ids_to_delete:
            await db.delete(existing_steps[step_id])
        if ids_to_delete:
            await db.flush()

        # 4. Update surviving existing steps' role/position/params — NEVER
        #    block_id (already rejected above as identity abuse). The matching instance-step's own
        # params are kept in sync
        #    (sync_instance_step_params — a no-op today for every reachable
        #    private blueprint; see this module's own docstring additions).
        steps_by_id: dict[UUID, AutomationStep] = {}
        # A step whose params changed (its prompt, its settings) loses
        # its approvals; a step the save leaves alone keeps them (its rows are updated in
        # place, never recreated, so the instance step - the approvals' key - survives).
        changed_instance_steps: dict[UUID, UUID] = {}
        for step_id, payload_step in payload_by_id.items():
            existing = existing_steps.get(step_id)
            if existing is None:
                continue
            if existing.params != payload_step.params and step_id in instance_steps:
                changed_instance_steps[step_id] = instance_steps[step_id].id
            existing.role = payload_step.role
            existing.position = payload_step.position
            existing.params = payload_step.params
            existing.updated_at = datetime.now(UTC)
            steps_by_id[step_id] = existing
            sync_instance_step_params(instance_steps.get(step_id), payload_step.params)
        cleared_approvals = await approvals_svc.clear_step_approvals(db, changed_instance_steps)

        # 5. Insert new steps — the client-supplied id becomes the real primary
        #    key (a plain UUID column, no sequence to violate); output_key/
        #    container_step_id are still deferred to step 6. A
        #    matching automation_instance_steps row is created for every NEW
        #    step (params copied verbatim, same "instance starts out equal to
        #    the blueprint default" posture as create_automation) — a
        #    SURVIVING step's instance-step row already exists (step 4 just
        #    synced its params) and a DELETED step's instance-step row
        #    cascades automatically via its own ON DELETE CASCADE (step 3) —
        #    nothing to do on that side.
        for step_id, payload_step in payload_by_id.items():
            if step_id in existing_steps:
                continue
            new_step = AutomationStep(
                id=step_id,
                automation_id=automation.id,
                block_id=payload_step.block_id,
                personal_skill_id=payload_step.personal_skill_id,
                role=payload_step.role,
                position=payload_step.position,
                params=payload_step.params,
            )
            db.add(new_step)
            steps_by_id[step_id] = new_step
            new_instance_step = AutomationInstanceStep(
                instance_id=instance.id,
                step_id=step_id,
                params=payload_step.params,
            )
            db.add(new_instance_step)
            # Step 10's cursor recompute below reads instance_steps — without
            # this, a brand-new TRIGGER step added by this same save would
            # have no instance-step row to find yet (its own row was just
            # `db.add`ed above, not indexed) and would never get a
            # next_run_at at all (there is no blueprint-step
            # fallback column left to fall back to).
            instance_steps[step_id] = new_instance_step
        await db.flush()  # every step row now physically exists, incl. new ones

        # 6. Set FINAL output_key/container_step_id on every step now that every
        #    row exists (handles forward references to a step defined later in
        #    the payload, and completes the swap-dodge from step 2).
        for step_id, payload_step in payload_by_id.items():
            step = steps_by_id[step_id]
            step.output_key = payload_step.output_key
            step.container_step_id = payload_step.container_step_id
        await db.flush()

        # 7. Mint ONE new webhook-trigger sidecar PER new trigger/webhook
        #    step (the retired at-most-one cap), through the
        #    SAME path create_automation uses. The final `webhooks`
        #    response list is built AFTER commit, via
        #    `load_webhook_credentials`
        #    — that is the ONE place every read site orders these rows by
        #    (position, created_at, id); this loop only needs to remember
        #    which URL got which freshly-minted secret. **Reproduced
        #    live:** the OLD version of this loop appended straight into
        #    `minted_webhooks` in `new_webhook_trigger_ids` order — the
        #    PAYLOAD's order, not step position — so a save adding two new
        #    webhook triggers could return `webhooks[0]` naming a
        #    DIFFERENT step than the very next GET's `webhooks[0]`.
        minted_webhook_secrets_by_url: dict[str, str] = {}
        for new_step_id in new_webhook_trigger_ids:
            trigger_block = blocks_by_id[payload_by_id[new_step_id].block_id]
            (
                minted_url,
                minted_secret,
                _minted_auth_type,
                _minted_signature_header,
            ) = await mint_trigger_webhook(
                db, automation.id, new_step_id, trigger_block, instance_id=instance.id
            )
            minted_webhook_secrets_by_url[minted_url] = minted_secret

        # 7b. Mint the (at most one) new OUTBOUND delivery-webhook sidecar, through the SAME path
        # create_automation
        #     uses.
        minted_delivery_webhook_secret: str | None = None
        minted_delivery_webhook_auth_type: str | None = None
        minted_delivery_webhook_signature_header: str | None = None
        if new_delivery_webhook_ids:
            new_step_id = new_delivery_webhook_ids[0]
            new_step_payload = payload_by_id[new_step_id]
            delivery_block = blocks_by_id[new_step_payload.block_id]
            # enforced in _identity_and_mint_issues (a new webhook-delivery id
            # only lands here once its delivery_webhook.target_url passed
            # validation)
            assert new_step_payload.delivery_webhook is not None
            (
                minted_delivery_webhook_secret,
                minted_delivery_webhook_auth_type,
                minted_delivery_webhook_signature_header,
            ) = await mint_delivery_webhook(
                db,
                automation.id,
                new_step_id,
                delivery_block,
                new_step_payload.delivery_webhook.target_url,
                instance_id=instance.id,
            )

        # 8. Insert paths — a color is auto-assigned from the handoff palette for
        #    any path the payload left blank, deterministic by that path's
        #    position within its OWN condition's path list in the payload (every
        #    path counts toward the position, not just auto-assigned ones — else
        #    a blank path following an EXPLICITLY-colored sibling could collide
        #    with that sibling's color instead of advancing past it).
        path_index_by_condition: dict[UUID, int] = defaultdict(int)
        for path_in in body.paths:
            idx = path_index_by_condition[path_in.condition_step_id]
            path_index_by_condition[path_in.condition_step_id] += 1
            color = path_in.color
            if not color:
                color = AUTOMATION_PATH_COLOR_PALETTE[idx % len(AUTOMATION_PATH_COLOR_PALETTE)]
            db.add(
                AutomationPath(
                    id=path_in.id or uuid4(),
                    automation_id=automation.id,
                    condition_step_id=path_in.condition_step_id,
                    outcome_key=path_in.outcome_key,
                    name=path_in.name,
                    color=color,
                    when=path_in.when,
                )
            )
        await db.flush()  # paths exist before edges reference them (composite FK)

        # 9. Insert edges.
        for edge_in in body.edges:
            db.add(
                AutomationEdge(
                    automation_id=automation.id,
                    from_step_id=edge_in.from_step_id,
                    to_step_id=edge_in.to_step_id,
                    outcome_key=edge_in.outcome_key,
                )
            )

        # 10. Recompute (or clear) every trigger step's scheduler cursor from
        #     its (possibly new) EFFECTIVE params — same rule PATCH-enable/
        #     resume use, via effective_trigger_params (a no-op today, see
        #     this module's docstring additions). Disabled/paused/errored
        #     instances keep their cursors clear rather than silently
        #     starting to tick again from an edit. Checked on the INSTANCE's
        #     own status — the only place this state lives since migration
        #     0094 dropped the blueprint's own now-superseded
        #     columns.
        for step in steps_by_id.values():
            if step.role != StepRole.TRIGGER:
                continue
            inst_step = instance_steps.get(step.id)
            if inst_step is None:
                continue
            if instance.status == AutomationStatus.ACTIVE:
                block = blocks_by_id.get(step.block_id)
                caps = (block.caps if block else None) or {}
                next_run = compute_next_run_at(
                    effective_trigger_params(step.params, inst_step.params),
                    caps,
                )
                inst_step.next_run_at = next_run
            else:
                inst_step.next_run_at = None

        instance.updated_at = datetime.now(UTC)
        automation.updated_at = datetime.now(UTC)
        await db.commit()
        approvals_svc.audit_cleared(
            user_id, automation.id, cleared_approvals, reason="step_changed"
        )

        # This function's own `db` session already holds a loaded (now STALE)
        # `automation.steps` collection from `load_steps` above (a plain
        # `selectinload` re-query does NOT refresh an already-loaded relationship
        # — its cached collection would still list steps this save just deleted
        # and omit ones it just inserted, even though the DB rows are correct).
        # Expiring exactly these three relationships (not the whole object —
        # `expire_all()`/a bare `db.expire(automation)` would also expire scalar
        # columns like `.id`, and accessing an expired scalar outside an awaited
        # context raises `MissingGreenlet`) forces the reload below to actually
        # re-fetch them from the DB rather than trusting the pre-write snapshot.
        db.expire(automation, attribute_names=["steps", "edges", "paths"])
        automation = await load_automation_with_graph(automation.id, user_id, db)
        blocked_map = await blocked_write_tools_by_block(automation, db, owner_id=user_id)
        webhooks = (
            with_secrets(
                await load_webhook_credentials(db, step_ids=new_webhook_trigger_ids),
                minted_webhook_secrets_by_url,
            )
            if new_webhook_trigger_ids
            else []
        )
        return automation_out(
            automation,
            instance=instance,
            instance_steps=instance_steps,
            include_graph=True,
            blocked_write_tools_by_block=blocked_map,
            webhooks=webhooks,
            delivery_webhook_secret=minted_delivery_webhook_secret,
            delivery_webhook_auth_type=minted_delivery_webhook_auth_type,
            delivery_webhook_signature_header=minted_delivery_webhook_signature_header,
            persona_info=await own_persona_info(db, automation, user_id),
            needs_tool_approval=await approvals_svc.needs_approval_for(db, user_id, automation),
        )


async def validate_automation_graph(
    user_id: UUID | None, automation_id: UUID, body: AutomationGraphSave
) -> GraphValidateResponse:
    """Read-only "would this save?" check for a candidate graph payload —

    ``user_id=None`` is a deliberate second call
    shape, used ONLY by ``backend.services.automation_blueprints_admin.
    validate_blueprint_graph`` to scope this to an ADMIN blueprint
    (``automations.user_id IS NULL``) — this function touches no
    ``AutomationInstance`` at all, so it needed no other change to support
    that caller; see ``load_automation_owned_by``'s own docstring for the
    ``None`` semantics this relies on. Every user-facing caller keeps
    passing a real user id.
    the composer's Validate button.

    Same payload schema as ``save_automation_graph`` so the composer can
    send its draft unchanged to either. Runs the EXACT SAME validation
    pipeline the save's pre-write checks do (``_compute_full_graph_issues``
    — the shared helper both call, so the two answers cannot drift apart)
    and returns whatever it finds — but never writes anything, so there is
    nothing to roll back and no version to advance.

    ``body.version`` is present (same schema) but DELIBERATELY IGNORED — no
    ``updated_at`` comparison, never a conflict. Optimistic-concurrency
    version checking exists to protect a WRITE from silently clobbering a
    concurrent one; a read-only validate has nothing to protect (it changes
    nothing) and no "reload and retry" workflow to gate.

    Ownership-enforced (``NotFoundError`` for another user's automation,
    identical to ``load_automation_owned_by``'s contract elsewhere). No row
    lock: ``save_automation_graph`` takes ``SELECT ... FOR UPDATE`` because
    it later performs a conditional WRITE gated on a value read earlier in
    the same transaction (the classic read-then-write race) — this function
    never writes, so there is no later write for a concurrent save to race
    against, and an ordinary (unlocked) read is exactly as correct as a
    locked one would be here.

    Never raises for a merely-invalid payload — ``issues`` (possibly empty)
    is reported in the response body. An empty ``issues`` list means this
    exact payload would save cleanly right now (mutations to blocks or
    other automations after this call could still change that answer by the
    time an actual Save is attempted — no lock is held, by design).

    SSRF pre-validation runs FIRST, before any DB session is even opened
    (hoisted out of the transaction): without a hoist, the DNS wait
    would happen *inside* the transaction this function's first SELECT
    opens, holding a pool connection checked out and idle for however long
    resolution takes, on a path any authenticated user can trigger
    repeatedly. Fixed by resolving candidate URLs straight off the raw
    payload (``_all_delivery_webhook_target_urls`` — no existing-steps/
    blocks lookup, so no DB read is needed to compute it) before this
    function touches the database at all, then threading the cached results
    through ``_compute_full_graph_issues`` exactly as the save path's own
    ``delivery_url_results`` does. Necessary trade: this runs BEFORE the
    ownership check below, so a URL aimed at another user's (or a
    nonexistent) ``automation_id`` still gets DNS-resolved before its
    eventual ``NotFoundError`` — accepted because the caller is already
    authenticated and ``validate_delivery_url`` performs only a DNS lookup
    + IP-range check, never an outbound connection, so this exposes no more
    than a resolution probe an authenticated user could already trigger via
    their OWN automation.
    """
    delivery_url_results = await _prevalidate_delivery_webhook_urls(
        _all_delivery_webhook_target_urls(body.steps)
    )

    async with session() as db:
        automation = await load_automation_owned_by(automation_id, user_id, db)
        await load_steps(automation, db)
        existing_steps: dict[UUID, AutomationStep] = {s.id: s for s in (automation.steps or [])}

        block_ids = {s.block_id for s in body.steps}
        blocks_by_id: dict[UUID, AutomationBlock] = {}
        if block_ids:
            if PERSONAL_SKILL_BLOCK_ID in block_ids:
                await ensure_personal_skill_block(db)
            blocks_result = await db.execute(
                select(AutomationBlock).where(AutomationBlock.id.in_(block_ids))
            )
            blocks_by_id = {b.id: b for b in blocks_result.scalars().all()}

        (
            issues,
            _new_webhook_trigger_ids,
            _new_delivery_webhook_ids,
        ) = await _compute_full_graph_issues(
            body,
            existing_steps,
            blocks_by_id,
            automation.id,
            user_id,
            db,
            delivery_url_results=delivery_url_results,
            persona_id=automation.persona_id,
        )
        return GraphValidateResponse(issues=issues)
