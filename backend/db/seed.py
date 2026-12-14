import logging

from sqlalchemy import select

from backend.constants import (
    DEFAULT_PLATFORM_VERSION,
    ENV_BOOTSTRAP_ADMIN_EMAIL,
    ENV_OIDC_AUDIENCE,
    ENV_OIDC_CLIENT_ID,
    ENV_OIDC_ISSUER,
    ENV_PUBLIC_URL,
    env_str,
    resolve_web_allowed_origin,
)
from backend.db.constants import (
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
    MaxAutonomy,
    TenantAuthSources,
)
from backend.db.models.automations import AutomationBlock
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.db.models.tenant import TenantConfig
from backend.db.session import AsyncSessionLocal
from backend.services import builtin_tools as builtin_tools_service
from backend.services._dev_seed import (
    DEV_SSO_SUBJECT,
    connect_dev_seed_user_to_all_personas,
    dev_auth_bypass_enabled,
)

logger = logging.getLogger(__name__)


def _oidc_fields_from_env() -> dict:
    """Read OIDC seed fields from env vars.  All optional — returns only set values."""
    fields: dict = {}
    issuer = env_str(ENV_OIDC_ISSUER, "").strip()
    if issuer:
        fields["oidc_issuer"] = issuer
    client_id = env_str(ENV_OIDC_CLIENT_ID, "").strip()
    if client_id:
        fields["oidc_client_id"] = client_id
    audience = env_str(ENV_OIDC_AUDIENCE, "").strip()
    if audience:
        fields["oidc_audience"] = audience
    # OIDC_JWKS_URI is intentionally ignored — JWKS URI is derived via discovery.
    return fields


def _frontend_url_from_env() -> str | None:
    """Read the frontend URL from WEB_ALLOWED_ORIGIN for first-boot seed.

    Returns the stripped+rstripped value when set, None otherwise.
    This is a seed-only read — after first boot, tenant_config.frontend_url is
    the authoritative source (admin-editable via Branding page).
    """
    value = resolve_web_allowed_origin().rstrip("/")
    return value if value else None


async def seed_tenant_config() -> None:
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(TenantConfig).limit(1))
        existing = result.scalar_one_or_none()

        if existing is None:
            # ── First-boot seed ───────────────────────────────────────────────
            public_url = env_str(ENV_PUBLIC_URL, "").strip().rstrip("/")
            if not public_url:
                raise RuntimeError(
                    "PUBLIC_URL env var required for first-boot seed of tenant_config.public_url. "
                    "Set PUBLIC_URL=https://your-collhive-host in backend/.env.dev "
                    "(or deployment env) and restart. After first boot, admins can edit "
                    "via the Branding page."
                )

            oidc_fields = _oidc_fields_from_env()
            frontend_url = _frontend_url_from_env()
            # auth_sources on a FRESH row: mirrors migration 0097's own backfill rule for an
            # EXISTING row exactly ("oidc when oidc_issuer is set, else
            # local") — without this, a fresh OIDC-configured install fell
            # through to the column's raw 'local' default regardless of
            # OIDC_ISSUER, hiding the SSO button (apps/admin's isOidcEnabled
            # ANDs auth_sources) on the exact install shape this fix
            # exists to support, with no local admin to fall back to either.
            auth_sources = (
                TenantAuthSources.OIDC
                if oidc_fields.get("oidc_issuer")
                else TenantAuthSources.LOCAL
            )
            db.add(
                TenantConfig(
                    tenant_name="CollHive",
                    app_display_name="CollHive Platform",
                    public_url=public_url,
                    frontend_url=frontend_url,
                    auth_sources=auth_sources,
                    **oidc_fields,
                )
            )
            await db.commit()
            seed_extras = list(oidc_fields.keys())
            if frontend_url:
                seed_extras.append("frontend_url")
            if seed_extras:
                logger.info(
                    "Seeded default TenantConfig with public_url=%s and extra fields: %s",
                    public_url,
                    seed_extras,
                )
            else:
                logger.info("Seeded default TenantConfig with public_url=%s", public_url)
            return

        # ── One-time backfill for existing deployments ────────────────────────
        backfilled: list[str] = []

        # Backfill OIDC fields when oidc_issuer is NULL and OIDC_ISSUER env is set.
        if existing.oidc_issuer is None:
            oidc_fields = _oidc_fields_from_env()
            if oidc_fields:
                for field, value in oidc_fields.items():
                    setattr(existing, field, value)
                backfilled.extend(oidc_fields.keys())

        # Backfill frontend_url from WEB_ALLOWED_ORIGIN when not yet set.
        if existing.frontend_url is None:
            frontend_url = _frontend_url_from_env()
            if frontend_url:
                existing.frontend_url = frontend_url
                backfilled.append("frontend_url")

        if backfilled:
            await db.commit()
            logger.info(
                "Backfilled config from env into existing tenant_config: %s",
                backfilled,
            )


async def seed_system_config() -> None:
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(SystemConfig).limit(1))
        if result.scalar_one_or_none() is not None:
            return
        db.add(SystemConfig(id=1, platform_version=DEFAULT_PLATFORM_VERSION))
        await db.commit()
        logger.info("Seeded default SystemConfig")


SCHEDULED_TRIGGER_DESCRIPTION = (
    "Runs the automation on a fixed schedule. Provide either cron (a 5-field "
    "expression, read in timezone; default UTC) or interval_seconds."
)


def _scheduled_trigger_parameter_schema() -> dict:
    """The Scheduled Trigger block's ``parameter_schema`` (decision 2026-11-17: ``cron`` +
    ``timezone`` replace the retired ``daily_at``)."""
    return {
        "type": "object",
        "properties": {
            "cron": {
                "type": "string",
                "description": (
                    "5-field cron expression (minute hour day-of-month month "
                    'day-of-week), e.g. "0 9 * * 1" for Mondays at 09:00.'
                ),
            },
            "timezone": {
                "type": "string",
                "description": (
                    'IANA timezone the cron is read in, e.g. "America/New_York" '
                    "(default UTC). Only with cron."
                ),
            },
            "interval_seconds": {
                "type": "integer",
                "minimum": 60,
                "description": "Run every N seconds (minimum 60). Wins over cron if both are set.",
            },
            "jitter_seconds": {
                "type": "integer",
                "minimum": 60,
                "maximum": 43200,
                "description": (
                    "Cron only: each run happens at a random time up to this many seconds "
                    "after the cron time (a window), e.g. 7200 with cron 0 9 * * * runs "
                    "sometime between 09:00 and 11:00."
                ),
            },
        },
    }


_FIRST_SEEDED_SCHEDULE_KEYS = {"cron", "timezone", "interval_seconds"}


async def _backfill_scheduled_trigger_schema(db) -> None:
    """Give every scheduled-trigger block seeded before the cron schema
    that schema (and a block whose schema
    properties are exactly the ones then seeded gets ``jitter_seconds``; the
    seeder otherwise skips an existing block,
    and enabling a blueprint refuses a param key its block does not declare).
    Only a block whose schema still declares ``daily_at`` is touched (an
    admin-authored block that never did is left exactly as written);
    idempotent: one that already declares ``cron`` is left alone."""
    blocks = (
        (
            await db.execute(
                select(AutomationBlock).where(
                    AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                    AutomationBlock.subtype == AutomationBlockSubtype.SCHEDULED,
                )
            )
        )
        .scalars()
        .all()
    )
    fresh = _scheduled_trigger_parameter_schema()["properties"]
    for block in blocks:
        schema = dict(block.parameter_schema or {})
        props = dict(schema.get("properties") or {})
        if set(props) == _FIRST_SEEDED_SCHEDULE_KEYS:
            # Exactly the schema first seeded (so not an admin-edited or
            # admin-authored block, and not one whose admin removed the key on
            # purpose): add the spread key only (an undeclared param key is a
            # 400 on enable / PATCH / graph save).
            props["jitter_seconds"] = fresh["jitter_seconds"]
            schema["properties"] = props
            block.parameter_schema = schema
            logger.info("Backfilled jitter_seconds onto automation_blocks %s", block.id)
            continue
        if "cron" in props or "daily_at" not in props:
            continue  # already current, or an admin block that never had daily_at
        props.pop("daily_at")
        props.update({k: v for k, v in fresh.items() if k not in props or k == "interval_seconds"})
        schema["properties"] = props
        schema.setdefault("type", "object")
        block.parameter_schema = schema
        if "daily_at" in (block.description or ""):
            block.description = SCHEDULED_TRIGGER_DESCRIPTION
        logger.info("Backfilled cron/timezone onto automation_blocks %s", block.id)


async def seed_automation_blocks() -> None:
    """Create the MVP + graph-model automation blocks if they do not already exist.

    Idempotent: matches EACH lookup on (kind, subtype, display_name) — the
    exact triple this function itself writes — so re-running seed_all() is a
    no-op even if block IDs differ between environments, and NEVER matches
    against an admin-authored block of the same kind/subtype.

    Previously, each lookup matched on (kind, subtype) ALONE via
    ``scalar_one_or_none()``. That is safe only while the seed's own row is
    the sole block of that (kind, subtype) — but admins can author further
    blocks of the same (kind, subtype) (e.g. a second trigger/scheduled block
    with different config) through the admin UI, and once a second row
    exists ``scalar_one_or_none()`` raises ``MultipleResultsFound``, crashing
    every subsequent boot. Fixed by (a) matching on ``display_name`` too, so
    the lookup identifies the seed's OWN row specifically rather than "any
    block of this kind/subtype", and (b) using ``.scalars().first()`` over a
    deterministic ``ORDER BY created_at, id`` instead of
    ``scalar_one_or_none()``, so a lookup can never raise even in a
    coincidental-name edge case. Each lookup only ever INSERTS when no match
    is found — it never updates or deletes a matched row (admin-created or
    its own), so an admin-created block of the same kind/subtype is always
    left untouched.

    No ``seeded``/``system`` marker column was added for this: no such
    column exists on ``automation_blocks`` (or anywhere else this file
    seeds) today, and introducing one is a migration + backfill — a bigger
    change than this crash fix needs. Matching on the exact display_name
    constant this function writes is the same pattern the ``ai_step`` block
    already used before this fix (see git history) and is sufficient to
    make every lookup identify the seed's own row without touching the
    schema.

    Blocks seeded:
      trigger   / scheduled  — produces next_run_at from interval_seconds / cron + timezone params.
      action    / ai_step    — "Daily Digest" block; source=free_prompt — a tool-less
      draft/summarise step, NOT a Supervisor
                                call. A useful scheduled automation beyond this example needs
                                an admin-authored source=library_skill ai_step block naming a
                                real skill; the seed alone doesn't provide one.
      delivery  / chat       — delivers the ai_step result as a chat message to the owner
                                (kind=delivery since migration 0069, was
                                kind=action/subtype=delivery before that refactor).
      condition / expression — "If / Else"; a generic predicate block (migration 0076). Not yet
                                consumed by the runner (that is
                                a later slice) — schema/seed only.
      for_each  / for_each   — "For Each"; the loop primitive block (migration 0076). Not yet
                                consumed by the runner.

    The runner (backend/automations/runner.py) reads:
      - trigger step params: ``interval_seconds`` or ``cron`` (+ ``timezone``)
        (see scheduler._compute_next_run_at)
      - ai_step block config: ``prompt_template``  (see runner._render_prompt)
      - delivery step: block.kind == AutomationBlockKind.DELIVERY (see runner)
    """
    async with AsyncSessionLocal() as db:
        # --- scheduled trigger block ----------------------------------------------
        existing_trigger = (
            (
                await db.execute(
                    select(AutomationBlock)
                    .where(
                        AutomationBlock.kind == AutomationBlockKind.TRIGGER,
                        AutomationBlock.subtype == AutomationBlockSubtype.SCHEDULED,
                        AutomationBlock.display_name == "Scheduled Trigger",
                    )
                    .order_by(AutomationBlock.created_at, AutomationBlock.id)
                )
            )
            .scalars()
            .first()
        )

        if existing_trigger is None:
            db.add(
                AutomationBlock(
                    kind=AutomationBlockKind.TRIGGER,
                    subtype=AutomationBlockSubtype.SCHEDULED,
                    display_name="Scheduled Trigger",
                    description=SCHEDULED_TRIGGER_DESCRIPTION,
                    config={},
                    parameter_schema=_scheduled_trigger_parameter_schema(),
                    max_autonomy=None,
                    caps={},
                    enabled=True,
                )
            )
            logger.info("Seeded automation_blocks: trigger/scheduled")
        else:
            await _backfill_scheduled_trigger_schema(db)

        # --- ai_step action block -------------------------------------------------
        existing_ai_step = (
            (
                await db.execute(
                    select(AutomationBlock)
                    .where(
                        AutomationBlock.kind == AutomationBlockKind.ACTION,
                        AutomationBlock.subtype == AutomationBlockSubtype.AI_STEP,
                        AutomationBlock.display_name == "Daily Digest",
                    )
                    .order_by(AutomationBlock.created_at, AutomationBlock.id)
                )
            )
            .scalars()
            .first()
        )

        if existing_ai_step is None:
            db.add(
                AutomationBlock(
                    kind=AutomationBlockKind.ACTION,
                    subtype=AutomationBlockSubtype.AI_STEP,
                    display_name="Daily Digest",
                    description=(
                        "Drafts a concise digest from the context this step's trigger "
                        "supplies. A genuine free_prompt example: "
                        "no skill, no routing — a pure summarise/draft step. Supports a "
                        "{focus} placeholder to customise the topic."
                    ),
                    config={
                        # The runner (runner._render_prompt) substitutes {key} placeholders
                        # using the step's params dict.  {focus} is declared in
                        # parameter_schema below so users can set it. A free_prompt ai_step
                        # runs as a persona with that persona's tools
                        # (backend/automations/ai_step_dispatch.py::
                        # run_free_prompt_step); this seeded example still drafts purely
                        # from what it is told, and its prompt says so. Migration 0118
                        # rewrites an existing install's row to these texts while they
                        # still equal the old seed byte for byte.
                        "prompt_template": (
                            "Draft a concise, actionable daily digest using only the "
                            "information below — do not look anything up or take any "
                            "action. {focus}"
                        ),
                    },
                    parameter_schema={
                        "type": "object",
                        "properties": {
                            "focus": {
                                "type": "string",
                                "description": (
                                    "What to include in the digest — the actual content "
                                    "to summarise/draft from, since this step has no "
                                    "tools of its own. "
                                    "E.g. \"Today's priorities: ship the release notes, "
                                    'follow up with the design review."'
                                ),
                            },
                        },
                        "required": ["focus"],
                    },
                    max_autonomy=MaxAutonomy.READ_ONLY,
                    caps={},
                    enabled=True,
                    source=AiStepSource.FREE_PROMPT,
                    source_skill_id=None,
                )
            )
            logger.info("Seeded automation_blocks: action/ai_step (Daily Digest, free_prompt)")

        # --- chat delivery block ---------------------------------------------------
        # The runner identifies a delivery step by block.kind == DELIVERY (migration
        # 0069, a first-class kind, not a shoehorned action subtype).
        existing_delivery = (
            (
                await db.execute(
                    select(AutomationBlock)
                    .where(
                        AutomationBlock.kind == AutomationBlockKind.DELIVERY,
                        AutomationBlock.subtype == AutomationBlockSubtype.CHAT,
                        AutomationBlock.display_name == "Chat Delivery",
                    )
                    .order_by(AutomationBlock.created_at, AutomationBlock.id)
                )
            )
            .scalars()
            .first()
        )

        if existing_delivery is None:
            db.add(
                AutomationBlock(
                    kind=AutomationBlockKind.DELIVERY,
                    subtype=AutomationBlockSubtype.CHAT,
                    display_name="Chat Delivery",
                    description=(
                        "Delivers the result of the preceding AI step as a chat message "
                        "to the automation's owner. No user-configurable parameters."
                    ),
                    config={},
                    parameter_schema={"type": "object", "properties": {}},
                    max_autonomy=None,
                    caps={},
                    enabled=True,
                )
            )
            logger.info("Seeded automation_blocks: delivery/chat")

        # --- condition/expression block ----------------------------
        # A single generic predicate — the operator vocabulary (gt/lt/eq/ne/gte/lte/
        # contains/matches/is_empty/non_empty) is an app-layer allowlist, not a DB
        # CHECK (one generic block over discrete predicate
        # subtypes). Path (outcome) rows live in automation_paths, not params —
        # "outcomes" is documented here for composer-UI shape only.
        existing_condition = (
            (
                await db.execute(
                    select(AutomationBlock)
                    .where(
                        AutomationBlock.kind == AutomationBlockKind.CONDITION,
                        AutomationBlock.subtype == AutomationBlockSubtype.EXPRESSION,
                        AutomationBlock.display_name == "If / Else",
                    )
                    .order_by(AutomationBlock.created_at, AutomationBlock.id)
                )
            )
            .scalars()
            .first()
        )

        if existing_condition is None:
            db.add(
                AutomationBlock(
                    kind=AutomationBlockKind.CONDITION,
                    subtype=AutomationBlockSubtype.EXPRESSION,
                    display_name="If / Else",
                    description=(
                        "Branches the automation based on a comparison against a "
                        "prior step's output. Each branch (e.g. yes/no) is a "
                        "separate path the composer can attach further steps to."
                    ),
                    config={},
                    parameter_schema={
                        "type": "object",
                        "properties": {
                            "left_ref": {
                                "type": "string",
                                "description": (
                                    "Reference to a prior step's output value, e.g. "
                                    '"{trigger.count}" or "{some_step.status}".'
                                ),
                            },
                            "operator": {
                                "type": "string",
                                "enum": [
                                    "gt",
                                    "lt",
                                    "eq",
                                    "ne",
                                    "gte",
                                    "lte",
                                    "contains",
                                    "matches",
                                    "is_empty",
                                    "non_empty",
                                ],
                                "description": "Comparison operator.",
                            },
                            "right": {
                                "type": "string",
                                "description": (
                                    "The value to compare against. Not required for "
                                    "is_empty/non_empty."
                                ),
                            },
                            "outcomes": {
                                "type": "array",
                                "description": (
                                    "The named branches this condition can take (e.g. "
                                    "yes/no). Backed structurally by the "
                                    "automation_paths table — this field documents "
                                    "the shape the composer UI presents."
                                ),
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "key": {"type": "string"},
                                        "name": {"type": "string"},
                                        "color": {"type": "string"},
                                    },
                                    "required": ["key", "name"],
                                },
                            },
                        },
                        "required": ["left_ref", "operator"],
                    },
                    max_autonomy=None,
                    caps={},
                    enabled=True,
                )
            )
            logger.info("Seeded automation_blocks: condition/expression (If / Else)")

        # --- for_each block -----------------------------------------
        # The loop primitive. Stays admin-authored (uniform node model — every step
        # has a block_id) per the locked decision; the admin block carries only a
        # default item cap + hard safety ceiling. The user binds the list to iterate
        # + per-run cap in the step's params at compose time.
        existing_for_each = (
            (
                await db.execute(
                    select(AutomationBlock)
                    .where(
                        AutomationBlock.kind == AutomationBlockKind.FOR_EACH,
                        AutomationBlock.subtype == AutomationBlockSubtype.FOR_EACH,
                        AutomationBlock.display_name == "For Each",
                    )
                    .order_by(AutomationBlock.created_at, AutomationBlock.id)
                )
            )
            .scalars()
            .first()
        )

        if existing_for_each is None:
            db.add(
                AutomationBlock(
                    kind=AutomationBlockKind.FOR_EACH,
                    subtype=AutomationBlockSubtype.FOR_EACH,
                    display_name="For Each",
                    description=(
                        "Iterates over a list, running its contained steps once per "
                        "item (bound as {each.*}), up to a cap."
                    ),
                    config={"default_item_cap": 10},
                    parameter_schema={
                        "type": "object",
                        "properties": {
                            "list_ref": {
                                "type": "string",
                                "description": (
                                    "Reference to a prior step's output list to "
                                    'iterate over, e.g. "{trigger.items}".'
                                ),
                            },
                            "item_cap": {
                                "type": "integer",
                                "minimum": 1,
                                "description": (
                                    "Per-run cap on iterations. Cannot exceed the "
                                    "block's hard_ceiling."
                                ),
                            },
                        },
                        "required": ["list_ref"],
                    },
                    max_autonomy=None,
                    caps={"hard_ceiling": 100},
                    enabled=True,
                )
            )
            logger.info("Seeded automation_blocks: for_each/for_each (For Each)")

        await db.commit()


async def seed_bootstrap_admin() -> None:
    """First-boot only: mint the bootstrap local admin if BOOTSTRAP_ADMIN_EMAIL
    is set and no active local admin exists yet.

    Deliberately gated on "no active local admin exists" rather than "every
    boot" — a restart with the same env var still set must not silently
    invalidate a setup link nobody has used yet. Once the bootstrap admin
    row exists (active, local, role admin — true from the moment it's
    created, independent of whether a password has been set), this is a
    no-op on every subsequent boot; `python -m backend.cli bootstrap-admin`
    is the explicit, deliberate way to mint a fresh link afterwards (lost
    link, rotation, etc.) — see `backend.services.auth_local.mint_bootstrap_admin`.

    Logs the ONE-TIME setup link at INFO with a clear marker. Never logs a
    password — there isn't one yet.
    """
    email = env_str(ENV_BOOTSTRAP_ADMIN_EMAIL, "").strip()
    if not email:
        return

    from backend.services.auth_local import has_active_local_admin, mint_bootstrap_admin
    from backend.services.auth_web import get_public_url_value

    if await has_active_local_admin():
        return

    public_url = await get_public_url_value()
    result = await mint_bootstrap_admin(email, public_url=public_url)
    logger.info(
        "BOOTSTRAP ADMIN SETUP LINK (one-time, use it to set the admin password): %s "
        "[email=%s] (the same token also works at <Studio origin>/admin/setup/%s — "
        "sign in at Studio once the password is set)",
        result.setup_link,
        result.email,
        result.setup_token,
    )


async def seed_dev_admin_deactivation() -> None:
    """Deactivate the seeded dev-bypass admin user at boot whenever
    ``DEV_AUTH_BYPASS`` is off (point 2) — so it can never
    count as an admin able to sign in (``_auth_shared.
    count_admins_able_to_sign_in`` also excludes it unconditionally, as a
    second, independent line of defence) and stops showing up as an
    ACTIVE row anywhere active-only logic looks.

    Idempotent: logs at INFO only the ONE boot it actually flips the flag
    (or creates nothing at all — a no-op when the row doesn't exist yet,
    or is already inactive). Every later boot with the bypass still off
    is a silent no-op.

    **No-op when the bypass is ON** — deliberately does not touch the row
    at all in that case (not even to reactivate it): behaviour is
    unchanged for dev tooling (point 4). Reactivation happens
    lazily, the moment someone actually signs in through the bypass again
    — see ``backend.auth.dev.get_or_create_dev_admin``.
    """
    if dev_auth_bypass_enabled():
        return
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(User).where(User.sso_subject == DEV_SSO_SUBJECT))
        user = result.scalar_one_or_none()
        if user is None or not user.active:
            return
        user.active = False
        user.credential_version = user.credential_version + 1
        await db.commit()
        logger.info("Dev admin user deactivated at boot (DEV_AUTH_BYPASS is off): %s", user.email)


async def seed_dev_admin_persona_connections() -> None:
    """With ``DEV_AUTH_BYPASS`` on, connect the dev-bypass seed user (when
    it exists) to every persona (access is
    persona connections only; dev tooling only, see
    ``backend.services._dev_seed.connect_dev_seed_user_to_all_personas``).
    A no-op with the bypass off, or before the seed user's first sign-in
    (``get_or_create_dev_admin`` connects it then)."""
    if not dev_auth_bypass_enabled():
        return
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(User.id).where(User.sso_subject == DEV_SSO_SUBJECT))
        user_id = result.scalar_one_or_none()
        if user_id is None:
            return
        added = await connect_dev_seed_user_to_all_personas(db, user_id)
        await db.commit()
        if added:
            logger.info("Dev admin connected to %d persona(s) at boot", added)


async def seed_builtin_server() -> None:
    """Create the built-in tools server row when missing.

    Idempotent and non-destructive: an existing row is left exactly as the
    admin has it (enabled or disabled), and it is attached to no persona."""
    async with AsyncSessionLocal() as db:
        await builtin_tools_service.ensure_builtin_server(db)


async def seed_default_sandbox_runner() -> None:
    """With no runner row and ``SANDBOX_RUNNER_URL`` set, create the Default sandbox
    runner from it and its token / CA (and give the live rows made before runners existed that
    runner, in the same transaction). A no-op from then on: the database is authoritative."""
    from backend.services.sandbox_runners import seed_default_runner

    await seed_default_runner()


async def seed_all() -> None:
    await seed_tenant_config()
    await seed_system_config()
    await seed_default_sandbox_runner()
    await seed_builtin_server()
    await seed_automation_blocks()
    await seed_bootstrap_admin()
    await seed_dev_admin_deactivation()
    await seed_dev_admin_persona_connections()
