"""SQLAlchemy ORM models for the Automations domain.

Eleven tables:
  automation_blocks            — admin-authored, parameterized block templates.
  automations                  — a BLUEPRINT: the shared definition (steps/
                        edges/paths). (migration 0090)
                        ``user_id`` is nullable (NULL = an admin-authored,
                        potentially-shared blueprint; non-NULL = a user's own
                        private blueprint) and ``published`` gates visibility
                        of an admin blueprint — see the class docstring.
  automation_instances          — migration 0090: one row per
                        (blueprint, user) who has enabled that blueprint —
                        the per-owner runtime state (enabled/status/
                        last_run_at/last_error/monitoring conversation) that
                        used to live directly on ``automations``.
  automation_instance_steps     — per-(instance, step) runtime
                        state (the user's own param overlay, the trigger
                        cursor, the delivery thread) — the same pattern
                        migration 0078 pushed onto ``automation_steps`` one
                        level down, now pushed one level down again.
  automation_runs                — one row per executed run of
                        an instance, with its terminal status/token usage.
  automation_run_deliveries      — which delivery conversation(s)
                        a given run posted to (the per-run "Deliveries"
                        thread list).
  automation_steps              — individual steps within a blueprint (block references).
  automation_paths              — a condition step's named outcomes ("branches"),
                        migration 0076.
  automation_edges              — the DAG connecting steps (fan-out/fan-in/
                        branching), migration 0076.
  automation_trigger_webhooks  — per-automation INBOUND webhook credential
                        (sibling 1:1 to automations; token + hmac
                        auth; renamed from ``automation_webhooks`` in
                        migration 0071, ahead of the sibling
                        OUTBOUND table below). Migration 0090 adds a nullable
                        ``instance_id`` alongside the kept ``automation_id``
                        — see that model's docstring.
  automation_delivery_webhooks — per-automation OUTBOUND delivery webhook
                        credential (migration 0072;
                        sibling 1:1 to automations, mirrors the trigger
                        table flipped for outbound — see that model's
                        docstring for why the two are separate tables). Same
                        ``instance_id`` addition as the trigger sidecar.

No API, scheduler, or runner code lives here — this is storage only.

**Migration 0090 was additive/schema-only.** The new
``automation_instances``/``automation_instance_steps``/``automation_runs``/
``automation_run_deliveries`` tables, the nullable ``instance_id`` columns
on the webhook sidecars, and ``automations.user_id`` becoming nullable +
gaining ``published`` were backfilled from the data that existed at the
time and left unread by every service/runner/scheduler/API.

**The engine was re-pointed onto the instance
tables.** ``backend/automations/scheduler.py``/``runner.py``/
``graph_runner.py`` and ``backend/services/automations.py``/
``automation_graph.py`` read/write ``automation_instances``/
``automation_instance_steps`` as the live truth (owner, status, the
scheduler cursor, monitoring/delivery conversations, the params overlay —
see ``AutomationInstance``/``AutomationInstanceStep``'s own docstrings for
the details); ``automation_runs``/``automation_run_deliveries`` are written
for every run. The blueprint's own legacy columns
(``automations.enabled``/``status``/``last_run_at``/``last_error``/
``conversation_id``, ``automation_steps.params``/``next_run_at``/
``delivery_conversation_id``) WRITE-THROUGH for one slice, because the user
API and the sidebar still read them directly.

**Migration 0094 moved those readers onto the instance
tables and DROPPED every write-through column.** ``backend/api/automations.py``
+ ``backend/services/automations.py``/``_automations_shared.py`` now build
every response from the caller's own ``AutomationInstance``/
``AutomationInstanceStep`` rows merged over the blueprint definition;
``backend/services/conversations.py``'s sidebar query reads the instance's
own ``conversation_id``. ``automations.enabled``/``status``/``last_run_at``/
``last_error``/``conversation_id`` and ``automation_steps.next_run_at``/
``delivery_conversation_id`` no longer exist — migration 0094 asserted every
row's blueprint/instance values agreed before dropping them (down migration
re-adds and re-populates them from the 1:1 instance, failing loudly if a
blueprint doesn't have exactly one). This also adds the FIRST way to reach an
admin-authored blueprint from the user side: ``GET /api/automations/blueprints``
(published admin blueprints) and ``POST``/``DELETE
/api/automations/blueprints/{id}/enable`` (create/delete the caller's own
instance — the enable-time RBAC/enabled grant check
lives in ``backend/services/automation_blueprints.py``). See
``ARCHITECTURE.md``'s "Automations" section for the full design.

Migration 0076 layers an explicit DAG model on top of the
original linear trigger->condition->action->delivery chain WITHOUT breaking
it: ``automation_paths``/``automation_edges`` are new tables, and
``automation_steps`` gains ``container_step_id``/``output_key``/
``next_run_at`` — all additive. The OLD role+position runner/scheduler
(``backend/automations/runner.py`` / ``scheduler.py``) were UNCHANGED by
that migration and kept reading ``automations.next_run_at`` +
(``role``, ``position``) ordering; nothing executed the graph yet.

Migration 0078 re-keys the per-automation RUNTIME STATE
onto the step that owns it, the scheduler cursor
moves from ``automations.next_run_at`` to ``automation_steps.next_run_at``
(one cursor per TRIGGER step, populated by 0076 and re-backfilled by 0078;
``automations.next_run_at`` is DROPPED), and the "single"-mode delivery
conversation moves from ``automations.delivery_conversation_id`` to
``automation_steps.delivery_conversation_id`` (one per DELIVERY step,
backfilled from the automation's single delivery step;
``automations.delivery_conversation_id`` is DROPPED). This is a pure
storage/plumbing move — the OLD linear runner/scheduler still execute every
run identically (behaviour-neutral); the DAG executor
(``backend/automations/graph_runner.py``) is wired in
later.
"""

import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship

from backend.db.base import Base
from backend.db.constants import (
    NOW,
    AutomationBlockKind,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
    MaxAutonomy,
    PathWhen,
    StepRole,
    sql_in,
)


class AutomationBlock(Base):
    """Admin-authored, reusable block template.

    A block is a parameterized template of one primitive stage in the
    trigger -> condition -> action -> delivery pipeline. Admins configure
    the fixed ``config`` portion and declare which parameters users may
    customise (``parameter_schema``). Action blocks carry an autonomy
    ceiling (``max_autonomy``); trigger/condition/delivery blocks leave it
    NULL.

    ``subtype`` is a validated CLOSED SET, kind-aware (migration 0065 added
    ``ck_automation_blocks_kind_subtype``, extended by migration 0066 for
    ``webhook``, re-scoped by migration 0069 to promote delivery to a
    first-class kind, again by migration 0072 to add
    outbound ``delivery/webhook``, and again by
    migration 0076 to add the graph-model primitives ``condition/expression``
    + ``for_each/for_each``; see
    ``backend.db.constants.AUTOMATION_BLOCK_VALID_SUBTYPES`` for the single
    source of truth consumed by the admin API validator and the block seed).
    Currently valid (kind, subtype) pairs — only what is actually built:
      trigger   -> scheduled, webhook
      action    -> ai_step
      delivery  -> chat, webhook
      condition -> expression  (a single generic predicate; the operator
                    vocabulary is an app-layer allowlist — see
                    AutomationBlockSubtype.EXPRESSION)
      for_each  -> for_each    (the loop primitive; see
                    AutomationBlockKind.FOR_EACH)
    New subtypes are added only once built — this is deliberately not an
    aspirational list.

    ``trigger/webhook`` (authoring slice) declares only the
    auth METHOD in ``config`` (``auth_type``: token|hmac, +
    ``signature_header``/``provider`` for hmac) — an external caller fires
    the automation (INBOUND); the per-automation credential is minted at
    compose time into ``automation_trigger_webhooks``.

    ``delivery/webhook`` declares the same auth
    vocabulary in ``config`` but is OUTBOUND — CollHive POSTs the ai_step
    result to a user-supplied target URL at compose time, minting a
    CollHive-generated signing secret into ``automation_delivery_webhooks``
    (see that model's docstring for why this is a separate table from the
    inbound one).
    """

    __tablename__ = "automation_blocks"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("kind", AutomationBlockKind),
            name="ck_automation_blocks_kind",
        ),
        sa.CheckConstraint(
            f"max_autonomy IS NULL OR {sql_in('max_autonomy', MaxAutonomy)}",
            name="ck_automation_blocks_max_autonomy",
        ),
        sa.CheckConstraint(
            "(kind = 'trigger' AND subtype IN ('scheduled', 'webhook')) "
            "OR (kind = 'action' AND subtype IN ('ai_step')) "
            "OR (kind = 'delivery' AND subtype IN ('chat', 'webhook')) "
            "OR (kind = 'condition' AND subtype IN ('expression')) "
            "OR (kind = 'for_each' AND subtype IN ('for_each'))",
            name="ck_automation_blocks_kind_subtype",
        ),
        # ai_step Source (migration 0084). NULL on
        # every non-ai_step block, mirroring max_autonomy's own treatment —
        # see that migration's docstring for why the (kind, subtype)
        # scoping stays app-layer, not a DB CHECK on this column.
        sa.CheckConstraint(
            "source IS NULL OR source IN ('library_skill', 'free_prompt', 'personal_skill')",
            name="ck_automation_blocks_source",
        ),
        # 'unrestricted' belongs to the same generic system block.
        sa.CheckConstraint(
            "max_autonomy IS DISTINCT FROM 'unrestricted' "
            "OR id = '00000000-0000-4000-8000-0000000858a1'::uuid",
            name="ck_automation_blocks_unrestricted_autonomy",
        ),
        # 'personal_skill' belongs to the one generic system block.
        sa.CheckConstraint(
            "source IS DISTINCT FROM 'personal_skill' "
            "OR id = '00000000-0000-4000-8000-0000000858a1'::uuid",
            name="ck_automation_blocks_personal_skill_source",
        ),
        # Pairing: library_skill requires source_skill_id; free_prompt (and
        # an unset source) forbid it. A CASE, not an OR-chain of `(source =
        # 'x' AND ...)` terms — see migration 0084's docstring: the OR-chain
        # form silently ACCEPTS `source IS NULL, source_skill_id IS NOT
        # NULL` because `source = 'x'` evaluates to NULL (not FALSE) when
        # source is NULL, and Postgres CHECK constraints treat a NULL
        # result as satisfied.
        sa.CheckConstraint(
            "CASE "
            "WHEN source = 'library_skill' THEN source_skill_id IS NOT NULL "
            "WHEN source = 'free_prompt' THEN source_skill_id IS NULL "
            "ELSE source_skill_id IS NULL "
            "END",
            name="ck_automation_blocks_source_skill_pairing",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind = sa.Column(sa.Text, nullable=False)
    subtype = sa.Column(sa.Text, nullable=False)
    display_name = sa.Column(sa.Text, nullable=False)
    description = sa.Column(sa.Text, nullable=True)
    # Admin-fixed configuration (not user-editable).
    config = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    # JSON Schema fragment describing which params users may set.
    parameter_schema = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    # Autonomy ceiling: NULL for trigger/condition blocks; 'read_only' for v1 action blocks.
    max_autonomy = sa.Column(sa.Text, nullable=True)
    # Rate/token/poll-floor limits set by admins.
    caps = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.text("true"))
    # Optional visibility gate: if set, only users who can reach this skill
    # (a connected, enabled persona offers it — check_skill_dispatchable,
    # backend.rbac.enforce) see the block in the user picker.  NULL = always
    # visible. This is a visibility/UX filter only — the per-call check_access
    # at the chokepoint + the autonomy ceiling remain the real security
    # boundary.
    required_skill_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("skills.id", ondelete="SET NULL"),
        nullable=True,
    )
    # ai_step Source mode: 'library_skill' |
    # 'free_prompt' | NULL (meaningless outside kind=action/subtype=ai_step
    # — see migration 0084). NOT the same thing as required_skill_id above:
    # that column is a picker VISIBILITY gate, never read by the runner;
    # this column IS what the runner dispatches on.
    source = sa.Column(sa.Text, nullable=True)
    # The skill a 'library_skill' ai_step dispatches. ON DELETE RESTRICT —
    # a block whose entire behaviour IS a specific skill must not silently
    # go inert when that skill is deleted (see migration 0084's docstring
    # for why this differs from required_skill_id's SET NULL).
    source_skill_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("skills.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # Reverse relationship: steps that reference this block (RESTRICT on delete).
    steps = relationship("AutomationStep", back_populates="block")


class Automation(Base):
    """A BLUEPRINT — the shared definition (steps/edges/paths) an owner can
    enable to get their own ``AutomationInstance``.

    Migration 0090 re-frames this table without changing a
    single existing column: it is now the definition/authoring side of the
    blueprint/instance split. Two shapes:

      - **A user's own private blueprint** — ``user_id`` NOT NULL, the
        legacy shape every existing row has (backfilled with ``user_id``
        UNCHANGED). Private to that user; ``published`` is meaningless
        (always ``false``) for these rows.
      - **An admin-authored, potentially-shared blueprint** — ``user_id``
        NULL. Not created by anything yet (there is no admin authoring
        surface yet); the column is nullable now so that surface
        has somewhere to write NULL when it lands.

    ``published`` (new, BOOLEAN NOT NULL DEFAULT false) is meaningful ONLY
    for an admin blueprint (``user_id IS NULL``) — the "status pill" in the
    admin composer ("Blueprint status pill =
    ``published``"). It has no meaning for a private blueprint and is left
    ``false`` on every one, including backfilled rows — nothing reads this
    column yet (the blueprint listing does: unpublished admin blueprints are invisible to
    ``GET /api/automations/blueprints``). Unpublishing never touches
    existing instances — they keep running until their owner or an admin
    explicitly disables them.

    (migration 0078), the scheduler cursor and the
    "single"-mode delivery conversation are NOT columns on this table — they
    lived, at that point, on the owning ``AutomationStep`` (``next_run_at`` on
    the TRIGGER step, ``delivery_conversation_id`` on the DELIVERY step) —
    see that model's docstring for where they live now.

    **``enabled``/``status``/``last_run_at``/``last_error``/``conversation_id``
    are GONE (migration 0094).** They described the SINGLE
    instance a private blueprint implicitly has (one blueprint, one owner,
    ``UNIQUE(blueprint_id, user_id)`` on ``AutomationInstance`` guarantees at
    most one) and were kept write-through-only for a while, purely
    because the user API and the sidebar still read them directly. Every reader has since moved
    every reader onto ``AutomationInstance`` (see that model's docstring) and
    dropped the columns — migration 0094 asserts every row's blueprint/
    instance values agreed before dropping them, so no data was lost. Read
    the instance instead; there is no fallback on this table any more.
    """

    __tablename__ = "automations"
    __table_args__ = (
        sa.CheckConstraint(
            "(user_id IS NULL) = (persona_id IS NULL)",
            name="ck_automations_persona_owner",
        ),
        sa.Index(
            "ix_automations_persona_id_own",
            "persona_id",
            postgresql_where=sa.text("persona_id IS NOT NULL"),
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Migration 0090: nullable — NULL = an admin-authored
    # blueprint (no owner); non-NULL = a user's own private blueprint. Every
    # legacy row has this NOT NULL and is left that way by the migration
    # (only the column's nullability changes, no existing value is touched).
    user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    # Migration 0141: the ONE persona an employee's own
    # automation belongs to — every AI step of it runs as that persona, its
    # skill steps use that persona's shared skills plus the owner's personal
    # skills homed on it. Set iff ``user_id`` is set (CHECK
    # ``ck_automations_persona_owner``); NULL on an admin blueprint, which
    # keeps its own persona link (``persona_automations``). Immutable: no
    # service or API path ever rewrites it. ON DELETE CASCADE — deleting the
    # persona deletes its employees' own automations (the BEFORE DELETE
    # trigger ``trg_automations_delete_own_instances`` removes the instance
    # first, since ``automation_instances.blueprint_id`` is RESTRICT).
    persona_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("personas.id", ondelete="CASCADE"),
        nullable=True,
    )
    display_name = sa.Column(sa.Text, nullable=False)
    # Admin-authored-blueprint visibility gate. Meaningless
    # (always false) for a private blueprint — see the class docstring.
    published = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # Steps that make up this automation (ordered by role + position).
    steps = relationship(
        "AutomationStep",
        back_populates="automation",
        cascade="all, delete-orphan",
        order_by="AutomationStep.position",
    )
    # Instances of this blueprint — deliberately NOT
    # cascade="all, delete-orphan": AutomationInstance.blueprint_id is
    # ON DELETE RESTRICT (a blueprint with instances cannot be deleted at
    # all, see that model's docstring), so there is no ORM-side delete
    # behaviour to configure here — a plain read-only collection.
    instances = relationship("AutomationInstance", back_populates="blueprint", viewonly=True)
    # DAG edges belonging to this automation (the
    # first code path that creates rows is documented on AutomationEdge).
    # cascade="all, delete-orphan" + passive_deletes=True (matching `steps`
    # above — see AutomationPath/
    # AutomationTriggerWebhook/AutomationDeliveryWebhook below for the same
    # pattern applied to their sidecar rows):
    #   - passive_deletes=True skips the ORM's pre-delete SELECT of this
    #     collection when it ISN'T already loaded, letting the DB's own
    #     ON DELETE CASCADE do the physical row removal (the cheap, common
    #     case).
    #   - cascade="all, delete-orphan" alone is NOT redundant with that: if
    #     the collection HAS already been loaded into the session (e.g. a
    #     future ``selectinload(Automation.edges)`` call — reproduced
    #     as a bug), passive_deletes=True on its own only
    #     suppresses the *load*; SQLAlchemy still processes the already-
    #     loaded rows on flush, and its default disposal for a `NOT NULL`
    #     FK with no delete cascade configured is to UPDATE it to NULL —
    #     racing ahead of, and defeating, the DB-level CASCADE
    #     (IntegrityError). With cascade="all, delete-orphan" present,
    #     already-loaded rows are instead issued explicit per-row DELETEs
    #     (never a nullifying UPDATE), so the fix holds regardless of
    #     whether the collection happens to be loaded at delete time.
    edges = relationship(
        "AutomationEdge",
        back_populates="automation",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    # Condition-step outcomes belonging to this automation.
    # Same cascade="all, delete-orphan" + passive_deletes=True pattern as
    # `edges` above — see that relationship's comment for the full
    # rationale. Was a bare ``backref`` (no passive_deletes at all) before
    # the cascade fix, which is the exact shape that raised
    # IntegrityError on delete for any automation with a condition step.
    paths = relationship(
        "AutomationPath",
        back_populates="automation",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    # Inbound trigger-webhook credential row(s) belonging to this automation
    # (see AutomationTriggerWebhook — `automation_id` is no longer globally
    # unique as of migration 0076, so this is a collection). Same
    # cascade="all, delete-orphan" + passive_deletes=True pattern as `edges`
    # above. Attribute kept singular (`webhook`, matching the pre-existing
    # backref name) even though it's a list — a pre-existing naming smell,
    # not introduced or fixed here.
    webhook = relationship(
        "AutomationTriggerWebhook",
        back_populates="automation",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    # Outbound delivery-webhook credential row(s) belonging to this
    # automation — mirrors `webhook` above for AutomationDeliveryWebhook.
    delivery_webhook = relationship(
        "AutomationDeliveryWebhook",
        back_populates="automation",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AutomationStep(Base):
    """One step within an automation — a reference to a block with user params.

    ``role``     — mirrors the block's kind: trigger | condition | action | delivery
                   | for_each (``delivery`` added by migration 0069;
                   ``for_each`` added by migration 0076
                   — a step's role always matches its block's kind
                   symmetrically).
    ``position`` — ordering within its role group (e.g. conditions ordered
                   0, 1, 2 …). The graph model repurposes this to
                   display-order-within-column: execution order for the
                   graph model comes from ``automation_edges`` (topological),
                   not ``position`` — but the OLD role+position runner
                   (unchanged by this migration) still uses it as the sole
                   ordering signal.
    ``params``   — user-supplied values validated against ``block.parameter_schema``.
                   (migration 0090), this is the
                   BLUEPRINT's DEFAULT for the param — ``AutomationInstanceStep.params``
                   is the owner's own overlay (see that model's docstring).
                   Unread by anything as such yet: no reader changed,
                   this is a forward-looking re-framing of what the column
                   MEANS, not a code change to how it's read.

    Graph-model additions (migration 0076 — see that
    migration's docstring for the full design):
      ``container_step_id`` — nullable self-FK; a step inside a ``for_each``
                   points at that for_each step (NULL = top-level, i.e. not
                   nested in any loop). At most one container per step
                   (single FK column = no multi-parent nesting).
                   ON DELETE CASCADE: deleting a for_each step deletes its
                   body — body steps reference ``{each.*}`` and are
                   meaningless outside the loop (locked decision).
      ``output_key`` — stable slug this step's output is exposed under for
                   ``{output_key.*}`` variable references (resolved by a
                   later slice). NULL for steps that don't publish a
                   variable (legacy/back-compat automations keep this NULL
                   throughout). Unique per automation.
    **``next_run_at``/``delivery_conversation_id`` are GONE (migration 0094).** They were the
    pre-graph-model-per-owner columns — ``next_run_at`` the scheduler cursor (per TRIGGER-role
    step), ``delivery_conversation_id`` the "single" ``conversation_mode``'s reused thread (per
    DELIVERY-role step) — kept write-through-only until ``AutomationInstanceStep`` (see that model's
    docstring) became the per-owner truth. Migration 0094 moved every reader onto the instance-step
    row and dropped both columns here, after migration 0094 asserted every
    row's blueprint/instance values agreed. Read the instance-step instead.

    FK semantics:
      automation_id      → automations.id       ON DELETE CASCADE  (dies w/ automation).
      block_id            → automation_blocks.id ON DELETE RESTRICT (in-use block undeletable).
      container_step_id  → automation_steps.id  ON DELETE CASCADE  (self-FK; loop
                            body dies with its for_each).
    """

    __tablename__ = "automation_steps"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("role", StepRole),
            name="ck_automation_steps_role",
        ),
        # output_key is the variable-namespace handle a step's output is
        # referenced by (``{output_key.path}`` — see automations/variables.py).
        # It MUST match the reference grammar (``[A-Za-z0-9_]+``) and must not
        # collide with the reserved roots ``trigger``/``each`` — otherwise a
        # reference to it fails SILENTLY (unparseable → dead ref, or dotted →
        # misclassified). DB-enforced so the handle and the grammar can't
        # diverge (migration 0077).
        sa.CheckConstraint(
            "output_key IS NULL OR "
            "(output_key ~ '^[A-Za-z0-9_]+$' AND output_key NOT IN ('trigger', 'each'))",
            name="ck_automation_steps_output_key_slug",
        ),
        sa.CheckConstraint(
            "NOT (personal_skill_id IS NOT NULL AND personal_skill_deleted)",
            name="ck_automation_steps_personal_skill_state",
        ),
        sa.Index("ix_automation_steps_automation_id", "automation_id"),
        sa.Index(
            "ix_automation_steps_personal_skill_id",
            "personal_skill_id",
            postgresql_where=sa.text("personal_skill_id IS NOT NULL"),
        ),
        sa.UniqueConstraint(
            "automation_id", "output_key", name="uq_automation_steps_automation_output_key"
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    automation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automations.id", ondelete="CASCADE"),
        nullable=False,
    )
    block_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_blocks.id", ondelete="RESTRICT"),
        nullable=False,
    )
    role = sa.Column(sa.Text, nullable=False)
    position = sa.Column(sa.Integer, nullable=False)
    # User-supplied parameter values (validated against block.parameter_schema at app layer).
    params = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    # --- Graph-model additions (migration 0076) ----------------
    container_step_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
        nullable=True,
    )
    output_key = sa.Column(sa.Text, nullable=True)
    # Migration 0141: the personal skill this step runs, named
    # directly (``block_id`` is then the generic system block,
    # ``PERSONAL_SKILL_BLOCK_ID``). ON DELETE SET NULL, with
    # ``personal_skill_deleted`` flipped to true by a BEFORE DELETE trigger
    # on ``skills`` first — the pair marks the step "broken" (its skill was
    # deleted); the owner replaces or removes it.
    personal_skill_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("skills.id", ondelete="SET NULL"),
        nullable=True,
    )
    personal_skill_deleted = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # Relationships
    automation = relationship("Automation", back_populates="steps")
    block = relationship("AutomationBlock", back_populates="steps")
    # Self-referential for_each nesting: container is the for_each step this
    # step's body belongs to; contained_steps is the reverse (a for_each
    # step's body).
    container = relationship("AutomationStep", remote_side=[id], back_populates="contained_steps")
    # Cascade="all, delete-orphan" + passive_deletes=True (see Automation.edges above for
    # the full two-part rationale this mirrors):
    #   - passive_deletes=True skips the ORM's pre-delete SELECT of this
    #     collection when it ISN'T already loaded, letting the DB's own ON
    #     DELETE CASCADE do the physical row removal (the cheap, common
    #     case).
    #   - cascade="all" is NOT redundant with that: if the collection HAS
    #     already been loaded into the session (e.g. a for_each step whose
    #     body was eagerly fetched), passive_deletes=True on its own only
    #     suppresses the *load* — SQLAlchemy still processes the
    #     already-loaded rows on flush, and because container_step_id is
    #     NULLABLE its default disposal is a *silent* UPDATE-to-NULL: the
    #     body steps survive as orphaned top-level rows instead of dying
    #     with their loop (worse than an IntegrityError — nothing surfaces).
    #     With the delete cascade configured, already-loaded rows are issued
    #     explicit per-row DELETEs on parent delete instead.
    #   - Deliberately "all" and NOT "all, delete-orphan" (on a NULLABLE FK,
    #     delete-orphan would also DELETE a body step merely REMOVED from the
    #     collection — but un-nesting (a step leaving its loop, container_step_id
    #     -> NULL) is a legitimate
    #     operation, not an orphaning. "all" covers the parent-delete
    #     case without turning un-nest into data loss.
    contained_steps = relationship(
        "AutomationStep",
        back_populates="container",
        cascade="all",
        passive_deletes=True,
    )
    # Edges leaving/entering this step (see AutomationEdge). Same
    # cascade="all, delete-orphan" + passive_deletes=True rationale as
    # Automation.edges above: from_step_id/to_step_id are NOT NULL + ON
    # DELETE CASCADE, so without BOTH — not passive_deletes=True alone —
    # SQLAlchemy could try to UPDATE-null them before the step is deleted
    # (if the collection happens to already be loaded) and fail
    # (IntegrityError) instead of letting the DB CASCADE do it.
    outgoing_edges = relationship(
        "AutomationEdge",
        foreign_keys="AutomationEdge.from_step_id",
        back_populates="from_step",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    incoming_edges = relationship(
        "AutomationEdge",
        foreign_keys="AutomationEdge.to_step_id",
        back_populates="to_step",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    # Condition outcomes ("branches") owned by this step when its role is
    # 'condition'. Same cascade="all, delete-orphan" +
    # passive_deletes=True pattern as outgoing_edges/incoming_edges above.
    # Was a bare ``backref`` (no passive_deletes) before the cascade
    # fix.
    paths = relationship(
        "AutomationPath",
        foreign_keys="AutomationPath.condition_step_id",
        back_populates="condition_step",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    # Inbound webhook credential minted for this step when its role is
    # 'trigger' and the trigger block is 'webhook'. 1:1
    # (step_id is UNIQUE) — SQLAlchemy infers uselist=False from that
    # constraint. Same cascade="all, delete-orphan" + passive_deletes=True
    # pattern as above; was a bare ``backref`` before the cascade fix
    # (the bug this closes: deleting a webhook-triggered automation raised
    # IntegrityError on automation_trigger_webhooks.automation_id).
    trigger_webhook = relationship(
        "AutomationTriggerWebhook",
        back_populates="step",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    # Outbound delivery-webhook credential minted for this step when its
    # role is 'delivery' and the delivery block is 'webhook'. Mirrors
    # trigger_webhook above.
    delivery_webhook_step = relationship(
        "AutomationDeliveryWebhook",
        back_populates="step",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AutomationPath(Base):
    """A condition step's named outcome ("branch"), migration 0076.

    A path = a real row (over the alternative of storing
    outcomes embedded in the condition step's ``params``): every branch a
    condition ``automation_steps`` row can produce is a row here, giving
    edge->outcome REFERENTIAL INTEGRITY (see ``AutomationEdge``'s composite
    FK) and a stable per-surface (composer paths bar, admin) identity —
    colour is a stored, re-colourable column, not derived.

    ``condition_step_id`` — the condition step this outcome belongs to.
    ``outcome_key``       — the branch's stable machine key (e.g. "yes"/"no");
                             referenced by ``automation_edges.outcome_key``
                             on edges LEAVING this condition.
    ``name``/``color``    — display metadata for the composer paths bar.

    ``UNIQUE(condition_step_id, outcome_key)`` — no duplicate outcome keys on
    the same condition, and it is the referenced side of
    ``AutomationEdge``'s composite FK (Postgres requires the referenced
    columns to carry a unique constraint).

    ``when`` (migration 0080) — ``'true'`` or ``'false'``
    (see ``PathWhen``), pinning which boolean branch this path represents.
    Replaces a positional convention (paths ordered by ``created_at``/``id``,
    first=true/second=false) the engine used as a placeholder —
    ``UNIQUE(condition_step_id, when)`` enforces at most one true and one
    false path per condition, DB-side. Consumed by
    ``backend.automations.graph_runner._select_outcome_key``.

    FK semantics:
      automation_id      → automations.id       ON DELETE CASCADE (path dies with automation).
      condition_step_id  → automation_steps.id  ON DELETE CASCADE (path dies with its
                           condition step).
    """

    __tablename__ = "automation_paths"
    __table_args__ = (
        sa.UniqueConstraint(
            "condition_step_id", "outcome_key", name="uq_automation_paths_condition_step_outcome"
        ),
        sa.UniqueConstraint(
            "condition_step_id", "when", name="uq_automation_paths_condition_step_when"
        ),
        sa.CheckConstraint(
            sql_in('"when"', PathWhen),
            name="ck_automation_paths_when",
        ),
        sa.Index("ix_automation_paths_automation_id", "automation_id"),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    automation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automations.id", ondelete="CASCADE"),
        nullable=False,
    )
    condition_step_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
        nullable=False,
    )
    outcome_key = sa.Column(sa.Text, nullable=False)
    name = sa.Column(sa.Text, nullable=False)
    color = sa.Column(sa.Text, nullable=False)
    # Which boolean branch this path represents ('true' | 'false') — see the
    # class docstring's "when" section + PathWhen.
    when = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # Explicit back_populates (not a bare `backref`) so the parent side can
    # carry cascade="all, delete-orphan" + passive_deletes=True — see
    # Automation.paths / AutomationStep.paths for the shared rationale
    # (the bare-backref shape here had no
    # passive_deletes at all, the exact gap that raised IntegrityError on
    # deleting an automation with a condition step).
    automation = relationship("Automation", back_populates="paths")
    condition_step = relationship(
        "AutomationStep", foreign_keys=[condition_step_id], back_populates="paths"
    )


class AutomationEdge(Base):
    """One edge of the automation DAG, migration 0076.

    A single table expresses fan-out (N edges from one step), fan-in (N
    edges into one step, e.g. multiple paths converging on a shared
    delivery), and branching (edges leaving a condition step, each carrying
    the ``outcome_key`` of the path it belongs to).

    ``outcome_key`` — NULL for a plain (non-branch) edge; set to a
    ``AutomationPath.outcome_key`` value for an edge leaving a condition
    step along a specific branch.

    ``UNIQUE(from_step_id, to_step_id, outcome_key) NULLS NOT DISTINCT`` — no
    duplicate edges (incl. two plain edges, both ``outcome_key`` NULL, between
    the same pair of steps — ``NULLS NOT DISTINCT`` treats NULL as equal).
    ``CHECK(from_step_id <> to_step_id)`` — no self-loop.

    Composite FK ``(from_step_id, outcome_key) -> automation_paths
    (condition_step_id, outcome_key)`` — branch integrity: an edge leaving a
    condition along a named branch must reference a REAL outcome of that
    condition. NULL semantics (Postgres default FK MATCH SIMPLE): if ANY
    column in a composite FK is NULL, the constraint is not checked for that
    row — so a plain edge (``outcome_key IS NULL``) is NEVER constrained by
    this FK (only branch edges are), which is exactly the intended
    behaviour. Verified by
    ``backend/tests/integration/test_automation_graph_schema.py``.

    App-layer invariant (NOT DB-enforced — not cheaply CHECK-able): both
    ``from_step_id`` and ``to_step_id`` belong to the edge's ``automation_id``.

    FK semantics:
      automation_id → automations.id      ON DELETE CASCADE (edge dies with automation).
      from_step_id  → automation_steps.id ON DELETE CASCADE (edge dies with either endpoint).
      to_step_id    → automation_steps.id ON DELETE CASCADE (edge dies with either endpoint).
    """

    __tablename__ = "automation_edges"
    __table_args__ = (
        sa.UniqueConstraint(
            "from_step_id",
            "to_step_id",
            "outcome_key",
            name="uq_automation_edges_from_to_outcome",
            # NULLS NOT DISTINCT (PG15+): a duplicate plain edge (both NULL
            # outcome_key) between the same two steps is rejected too, not just
            # duplicate branch edges. See migration 0076.
            postgresql_nulls_not_distinct=True,
        ),
        sa.CheckConstraint("from_step_id <> to_step_id", name="ck_automation_edges_no_self_loop"),
        sa.ForeignKeyConstraint(
            ["from_step_id", "outcome_key"],
            ["automation_paths.condition_step_id", "automation_paths.outcome_key"],
            name="fk_automation_edges_outcome_path",
        ),
        sa.Index("ix_automation_edges_automation_id", "automation_id"),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    automation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automations.id", ondelete="CASCADE"),
        nullable=False,
    )
    from_step_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
        nullable=False,
    )
    to_step_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
        nullable=False,
    )
    outcome_key = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    automation = relationship("Automation", back_populates="edges")
    from_step = relationship(
        "AutomationStep", foreign_keys=[from_step_id], back_populates="outgoing_edges"
    )
    to_step = relationship(
        "AutomationStep", foreign_keys=[to_step_id], back_populates="incoming_edges"
    )


class AutomationTriggerWebhook(Base):
    """Per-automation INBOUND webhook credential (token + hmac
    auth; table renamed from ``automation_webhooks``,
    migration 0071, ahead of the sibling OUTBOUND
    ``automation_delivery_webhooks`` table — see that migration).

    Sibling 1:1 to ``automations`` (mirrors the ``api_wrappers`` sidecar
    shape) — created only when an automation is composed from a
    ``trigger/webhook`` block (see ``backend/api/automations.py::create_automation``).

    ``webhook_id`` is the OPAQUE, unguessable URL locator
    (``POST /api/automations/webhooks/{webhook_id}``), minted via
    ``secrets.token_urlsafe`` — deliberately NOT the automation UUID, so the
    URL alone cannot be used to enumerate or guess at other automations.

    ``auth_type`` is a snapshot of the owning block's declared auth method at
    mint time (``token`` | ``hmac`` — migration 0068 widened the original
    token-only CHECK). Each mode is self-contained (the row carries
    everything the inbound endpoint needs at verify time — no read-back to
    the owning block) and mutually exclusive, enforced by
    ``ck_automation_trigger_webhooks_auth_shape``:

    ``token`` mode:
      ``secret_hash``      — a password-style sha256 hex digest of the
                              caller's secret token. The plaintext secret is
                              NEVER stored anywhere — it is returned exactly
                              once, in the compose (``create_automation``)
                              response, and is unrecoverable after that
                              (rotation = mint a new one; not built yet).
      ``encrypted_secret``/``signature_header`` are NULL.

    ``hmac`` mode (HMAC slice):
      ``encrypted_secret``  — pgcrypto ciphertext (``pgp_sym_encrypt``, same
                               DEK/pattern as ``llm_provider_credentials.api_key``)
                               of the shared secret. Unlike ``secret_hash``,
                               this MUST be reversible: HMAC verification
                               needs the original secret back to recompute
                               ``HMAC-SHA256(secret, raw_body)`` against the
                               caller-presented signature — a one-way hash
                               cannot do that. The plaintext is returned
                               exactly once on mint, same as the token
                               secret; only the ciphertext is ever persisted.
      ``signature_header``  — snapshot of the block's
                               ``config.signature_header`` (e.g.
                               "X-Hub-Signature-256") at mint time.
      ``secret_hash`` is NULL.

    v1 HMAC scope: generic HMAC-SHA256 over the RAW request body, presented
    as lowercase hex, tolerating an optional ``sha256=``/``<algo>=`` prefix
    (covers GitHub + any custom signer). Provider-specific timestamped
    schemes (Stripe, Slack) are OUT OF SCOPE for this change —
    ``config.provider`` stays a cosmetic label; this table carries no
    per-provider signing logic.

    ``step_id`` (migration 0076 — locked decision)
    RE-KEYS this credential to the specific TRIGGER STEP it belongs to
    (rather than the automation as a whole), so a future automation with N
    webhook triggers can mint one credential per trigger step.
    ``automation_id`` is KEPT (scope/cascade convenience — no longer
    globally unique) and backfilled: migration 0076 set ``step_id`` to each
    existing automation's single trigger step. ``step_id`` is nullable only
    to tolerate a pre-existing row with no matching step at backfill time
    (logged, not failed); every row minted going forward sets it — TRUE now:
    ``create_automation`` previously left ``step_id``
    NULL on every row it minted (only migration 0076's one-time backfill
    ever wrote it), which would have left rooting a
    webhook-triggered run on this column unable to find any automation
    composed after that migration; fixed by passing the freshly-flushed
    trigger step's id into both the token (ORM) and hmac (raw-SQL) insert
    branches in ``create_automation``.

    **Correction (migration 0095):** ``step_id`` alone
    stopped being the 1:1 key the moment a blueprint could be enabled by
    more than one user (onward) — the REAL 1:1 key is
    ``(instance_id, step_id)`` (see the ``UniqueConstraint`` in
    ``__table_args__``), so a second enabler of a shared webhook-triggered
    blueprint mints their OWN row for the SAME ``step_id`` rather than
    colliding with the first enabler's.
    """

    __tablename__ = "automation_trigger_webhooks"
    __table_args__ = (
        sa.CheckConstraint(
            "auth_type IN ('token', 'hmac')",
            name="ck_automation_trigger_webhooks_auth_type",
        ),
        sa.CheckConstraint(
            "(auth_type = 'token' AND secret_hash IS NOT NULL AND encrypted_secret IS NULL) "
            "OR (auth_type = 'hmac' AND encrypted_secret IS NOT NULL "
            "AND signature_header IS NOT NULL)",
            name="ck_automation_trigger_webhooks_auth_shape",
        ),
        # Migration 0095 — replaces the old
        # column-level UNIQUE(step_id): a SHARED blueprint's second enabler
        # must be able to mint their own credential for the SAME step (a
        # different instance_id), so the real 1:1 key is (instance_id,
        # step_id), not step_id alone. See AutomationTriggerWebhook's own
        # docstring and migration 0095's module docstring.
        sa.UniqueConstraint(
            "instance_id", "step_id", name="uq_automation_trigger_webhooks_instance_step"
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    webhook_id = sa.Column(sa.Text, nullable=False, unique=True, index=True)
    # No longer UNIQUE (migration 0076) — kept for scope/cascade
    # only; (instance_id, step_id) below is the new 1:1 key (migration 0095).
    automation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automations.id", ondelete="CASCADE"),
        nullable=False,
    )
    # No longer UNIQUE on its own (migration 0095) — see
    # __table_args__'s UniqueConstraint("instance_id", "step_id") above.
    step_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
        nullable=True,
    )
    # Migration 0090, re-keyed authoritative in
    # migration 0095: "one blueprint enabled by N users = N
    # inbound URLs, N minted secrets" — (instance_id, step_id)
    # is now the real UNIQUE key (see __table_args__ above), not step_id
    # alone.
    instance_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_instances.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    secret_hash = sa.Column(sa.Text, nullable=True)
    encrypted_secret = sa.Column(sa.LargeBinary, nullable=True)
    signature_header = sa.Column(sa.Text, nullable=True)
    auth_type = sa.Column(sa.Text, nullable=False, default="token", server_default="token")
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # Explicit back_populates (not a bare `backref`, which carried no
    # passive_deletes at all) so the parent sides — Automation.webhook /
    # AutomationStep.trigger_webhook — can define cascade="all,
    # delete-orphan" + passive_deletes=True. Without it, deleting ANY webhook-triggered
    # automation raised ``IntegrityError`` (SQLAlchemy nulled this row's NOT NULL
    # automation_id before the DB's ON DELETE CASCADE could fire) — a live
    # production 500.
    automation = relationship("Automation", back_populates="webhook")
    step = relationship("AutomationStep", back_populates="trigger_webhook")


class AutomationDeliveryWebhook(Base):
    """Per-automation OUTBOUND delivery webhook credential (migration 0072) — CollHive POSTs the
    ai_step result to a user-supplied target URL, signed so the receiver can verify it came
    from CollHive. Sibling 1:1 to ``automations`` (mirrors
    ``AutomationTriggerWebhook`` / the ``api_wrappers`` sidecar shape),
    created only when an automation is composed with a ``delivery/webhook``
    block (see ``backend/api/automations.py::create_automation``).

    Why a SEPARATE table from ``automation_trigger_webhooks`` rather than
    one unified table with a ``direction`` column (an
    earlier design decision): the two edges store genuinely different data —
    inbound mints a hosted ``webhook_id`` URL locator and stores a caller
    token as a one-way HASH (CollHive only ever *verifies* it); outbound
    stores a user-supplied ``target_url`` and stores the secret reversibly
    ENCRYPTED (CollHive must *send/sign* with it on every delivery). A
    unified row would be ``webhook_id`` XOR ``target_url``, hash-XOR-
    encrypted secret, and a shape CHECK spanning both directions — two
    clean tables beat one nullable-column matrix. The webhook "oneness"
    (shared vocabulary + sign/verify primitives) lives in the connector
    module (``backend/automations/webhooks.py`` for the HMAC signer,
    reused by ``backend/automations/delivery_webhook.py`` for the outbound
    signer + the SSRF guard), not in shared storage.

    ``target_url`` — the user-supplied HTTPS destination, validated by
    ``backend.automations.delivery_webhook.validate_delivery_url`` (the
    SSRF guard: https-only; rejects loopback/private/link-local/unique-
    local/multicast/reserved resolved addresses, including the
    169.254.169.254 cloud metadata address) at compose time (create) AND
    again immediately before every send (DNS can change between the two —
    see that module's docstring for the documented DNS-rebinding residual).

    ``auth_type`` ('token' | 'hmac'), snapshotted from the owning
    ``delivery/webhook`` block's declared ``config`` at mint time (mirrors
    ``AutomationTriggerWebhook``):
      token — the CollHive-generated secret is sent verbatim in the
              ``WEBHOOK_SECRET_HEADER`` header on every delivery POST; the
              receiver checks it.
      hmac  — the CollHive-generated secret signs the raw POST body
              (HMAC-SHA256, ``backend.automations.webhooks.compute_hmac_hex``)
              into ``signature_header``; the receiver verifies with the
              same secret.

    ``encrypted_secret`` is pgcrypto ciphertext (``pgp_sym_encrypt``, same
    DEK/pattern as ``AutomationTriggerWebhook.encrypted_secret`` /
    ``llm_provider_credentials.api_key``) — ENCRYPTED EVEN FOR
    ``auth_type='token'`` (unlike the inbound token mode, which only ever
    *verifies* and so can get away with a one-way hash): CollHive must send
    the plaintext secret on every outbound request, so it must be
    recoverable. The CollHive-generated plaintext is returned to the caller
    EXACTLY ONCE, on the ``POST /api/automations`` response that mints it
    (CollHive generates the secret, symmetric
    with the inbound trigger webhook) — never retrievable again after that.

    ``signature_header`` is NULL for ``token``, required (non-NULL) for
    ``hmac`` — enforced by ``ck_automation_delivery_webhooks_auth_shape``.

    ``step_id`` (migration 0076 — locked decision) RE-KEYS
    this credential to the specific DELIVERY STEP it belongs to, mirroring
    ``AutomationTriggerWebhook.step_id`` (see that docstring for the shared
    rationale — a future automation with N delivery steps can mint one
    credential per delivery step). ``automation_id`` is KEPT (scope/cascade)
    but no longer globally unique.

    **Correction (migration 0095):** see
    ``AutomationTriggerWebhook``'s matching correction — the REAL 1:1 key is
    now ``(instance_id, step_id)``, not ``step_id`` alone.
    """

    __tablename__ = "automation_delivery_webhooks"
    __table_args__ = (
        sa.CheckConstraint(
            "auth_type IN ('token', 'hmac')",
            name="ck_automation_delivery_webhooks_auth_type",
        ),
        sa.CheckConstraint(
            "(auth_type = 'token' AND signature_header IS NULL) "
            "OR (auth_type = 'hmac' AND signature_header IS NOT NULL)",
            name="ck_automation_delivery_webhooks_auth_shape",
        ),
        # Migration 0095 — replaces the old
        # column-level UNIQUE(step_id); see AutomationTriggerWebhook's
        # matching UniqueConstraint above for the shared rationale.
        sa.UniqueConstraint(
            "instance_id", "step_id", name="uq_automation_delivery_webhooks_instance_step"
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # No longer UNIQUE (migration 0076) — kept for scope/cascade
    # only; (instance_id, step_id) below is the new 1:1 key (migration 0095).
    automation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automations.id", ondelete="CASCADE"),
        nullable=False,
    )
    # No longer UNIQUE on its own (migration 0095) — see
    # __table_args__'s UniqueConstraint("instance_id", "step_id") above.
    step_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
        nullable=True,
    )
    # Migration 0090, re-keyed authoritative in
    # migration 0095 — mirrors AutomationTriggerWebhook.instance_id
    # above (see that column's comment for the full rationale). Read
    # by runner.py::_deliver_webhook's primary, (instance, step)-keyed
    # lookup (get_delivery_webhook_by_instance_step) — the step_id-only
    # fallback tier was removed (step_id is no longer globally
    # unique, so it could raise MultipleResultsFound); only the legacy
    # automation_id-scoped legacy fallback remains below it.
    instance_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_instances.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    target_url = sa.Column(sa.Text, nullable=False)
    auth_type = sa.Column(sa.Text, nullable=False, default="token", server_default="token")
    # Unlike AutomationTriggerWebhook, this is NEVER NULL — CollHive must be
    # able to send/sign with the secret for BOTH auth_type values, so it is
    # always reversibly encrypted, never a one-way hash. See the class
    # docstring for the full rationale.
    encrypted_secret = sa.Column(sa.LargeBinary, nullable=False)
    signature_header = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    # Same fix as AutomationTriggerWebhook.automation/.step above — see that
    # relationship's comment.
    automation = relationship("Automation", back_populates="delivery_webhook")
    step = relationship("AutomationStep", back_populates="delivery_webhook_step")


class AutomationInstance(Base):
    """One user's enabled INSTANCE of a blueprint (migration
    0090) — the "Reference" model.

    A blueprint (``Automation``) is the shared definition; an instance is
    the per-owner runtime state that used to live directly on ``automations``
    before this migration: whether it's enabled, its lifecycle ``status``,
    when it last ran, its last error, and its monitoring conversation. Every
    pre-existing ``automations`` row gets exactly one instance, backfilled
    with those five values copied VERBATIM from the automation row (the migration is
    additive/behaviour-neutral — see the module docstring) — a private
    blueprint today is, in effect, always "enabled by exactly its own
    owner," which is precisely what one backfilled instance expresses.

    ``UNIQUE(blueprint_id, user_id)`` — a user can enable a given blueprint
    at most once ("one instance per user per
    blueprint"). Attempting to enable the same blueprint twice is a 409 at
    the API layer (``POST /api/automations/blueprints/{id}/enable``), not expressible in storage at
    all.

    FK semantics:
      blueprint_id    → automations.id  ON DELETE RESTRICT (mirrors
                        automation_steps.block_id: a blueprint with live
                        instances cannot be deleted out from under them —
                        see AutomationBlock's own RESTRICT precedent).
      user_id         → users.id        ON DELETE CASCADE (the instance is
                        owned by, and dies with, its user — same as
                        Automation.user_id today).
      conversation_id → conversations.id ON DELETE SET NULL (mirrors
                        Automation.conversation_id — the monitoring thread
                        is recreated on next run if reaped).

    the live truth.** The scheduler
    (``backend/automations/scheduler.py``) claims due
    ``automation_instance_steps`` rows (one level below this table — see
    that class) and resolves the owning instance from them; the runner/
    graph-runner (``backend/automations/runner.py``/``graph_runner.py``)
    read/write ``enabled``/``status``/``last_run_at``/``last_error``/
    ``conversation_id`` on THIS row as the source of truth, and
    ``create_automation``/``update_automation``/``resume_automation``
    (``backend/services/automations.py``) write it on every mutation.

    the ONLY truth.** The blueprint's own legacy columns
    this replaced no longer exist (migration 0094) — ``automation_out``
    (``backend/services/_automations_shared.py``), the whole user API, and
    the conversations sidebar (``backend/services/conversations.py``) now
    read exclusively off this row; there is nothing left to keep in sync.
    """

    __tablename__ = "automation_instances"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("status", AutomationStatus),
            name="ck_automation_instances_status",
        ),
        sa.UniqueConstraint(
            "blueprint_id", "user_id", name="uq_automation_instances_blueprint_user"
        ),
        sa.CheckConstraint(
            "display_name IS NULL OR btrim(display_name) <> ''",
            name="ck_automation_instances_display_name_not_blank",
        ),
        sa.Index("ix_automation_instances_user_id", "user_id"),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    blueprint_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Migration 0197: the employee's own name for an enabled admin
    # blueprint; NULL = follow the blueprint's name. Read through
    # ``backend.services.automation_names`` (the effective name), never directly.
    display_name = sa.Column(sa.Text, nullable=True)
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default=sa.text("true"))
    status = sa.Column(
        sa.Text, nullable=False, default=AutomationStatus.ACTIVE, server_default="active"
    )
    last_run_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    last_error = sa.Column(sa.Text, nullable=True)
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    blueprint = relationship("Automation", back_populates="instances")
    # cascade="all, delete-orphan" + passive_deletes=True — same rationale
    # as every other automation-adjacent collection in this module (see
    # Automation.edges' comment for the full two-part explanation): lets
    # the DB's own ON DELETE CASCADE do the physical row removal in the
    # common (not-already-loaded) case, while still behaving correctly if
    # the collection happens to already be loaded in the session.
    steps = relationship(
        "AutomationInstanceStep",
        back_populates="instance",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    runs = relationship(
        "AutomationRun",
        back_populates="instance",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AutomationInstanceStep(Base):
    """Per-(instance, step) runtime state (migration 0090) —
    the SAME pattern migration 0078 pushed onto ``automation_steps`` one
    level down (a graph may have N triggers / N deliveries, so a cursor or
    delivery thread must be scoped to its own step, not shared automation-
    wide), pushed one level down again now that N *users* can enable one
    shared blueprint.

    ``params`` — the OWNER's own values for this step, overlaying
    ``automation_steps.params`` (the blueprint's DEFAULTS — see
    ``AutomationStep``'s docstring). The effective params for a run
    (``effective_step_params``, ``backend/automations/graph_runner.py``) are
    the block's defaults overlaid by this row. Backfilled VERBATIM from the
    corresponding ``automation_steps.params`` — for a private
    blueprint (today's only kind), "the owner's values" and "the blueprint's
    defaults" are the same thing, so copying reproduced the pre-existing
    behaviour exactly.

    ``next_run_at`` — populated ONLY for a TRIGGER-role step's instance row
    (mirrors ``automation_steps.next_run_at``'s OLD, now-dropped role-scoping
    — see ``AutomationStep``'s docstring). The scheduler
    (``backend/services/_automations_engine.py::claim_due_instance_trigger_steps``)
    claims THIS column directly.

    ``delivery_conversation_id`` — populated ONLY for a DELIVERY-role step's
    instance row using ``conversation_mode='single'``. The sole remaining
    "single"-mode delivery-thread column since migration 0094 dropped
    ``automation_steps.delivery_conversation_id``.

    ``UNIQUE(instance_id, step_id)`` — at most one runtime-state row per
    (instance, step) pair; this is also what makes the reconcile-by-step-
    identity path (``save_automation_graph``) able to find
    "the" instance-step row for a surviving step id.

    FK semantics:
      instance_id → automation_instances.id ON DELETE CASCADE (dies with
                    its instance).
      step_id     → automation_steps.id     ON DELETE CASCADE (dies with
                    its step — matches automation_steps' own CASCADE
                    posture on every other per-step sidecar in this module).
      delivery_conversation_id → conversations.id ON DELETE SET NULL
                    (recreate-on-next-use, mirrors automation_steps' own
                    column).
    """

    __tablename__ = "automation_instance_steps"
    __table_args__ = (
        sa.UniqueConstraint(
            "instance_id", "step_id", name="uq_automation_instance_steps_instance_step"
        ),
        sa.Index("ix_automation_instance_steps_next_run_at", "next_run_at"),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instance_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_instances.id", ondelete="CASCADE"),
        nullable=False,
    )
    step_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
        nullable=False,
    )
    params = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    next_run_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    delivery_conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    instance = relationship("AutomationInstance", back_populates="steps")
    step = relationship("AutomationStep")


class AutomationRun(Base):
    """One executed run of an ``AutomationInstance`` (migration
    0090). Backs the "one dated thread per run" — per-run status + token usage + "open thread".

    now written by every run.** ``graph_runner.run_graph``
    opens a row (``status='running'``) the moment it knows enough to (owner
    + root step resolved) and closes it — status/error/token_usage/
    finished_at — at every one of its return points, mirroring
    ``_execute_ai_step``'s own per-call ``finally``-based audit write one
    level up. The row's own id is minted once and reused, UNCHANGED, as the
    pre-existing per-run message-tagging token (``automation_run_id`` — see
    ``runner.py``'s module docstring) — the two were previously unrelated
    UUIDs; they are now the SAME value by construction, which is what makes
    ``messages.automation_run_id``'s FK (migration 0092) meaningful. The
    migration's own backfill wrote zero rows here (no historical run data to
    reconstruct — see that migration's docstring); only later runs
    have history.

    ``trigger`` reuses ``AutomationTrigger`` verbatim (see that StrEnum's
    docstring) — the same three-value vocabulary as
    ``audit_tool_calls.automation_trigger``, one level down (per-run instead
    of per-call).

    ``status`` uses the NEW ``AutomationRunStatus`` vocabulary — see that
    StrEnum's docstring for the full mapping from ``graph_runner.py``'s
    live exception matrix, and for why it is neither ``AuditStatus`` nor
    ``AutomationStatus`` reused.

    FK semantics:
      instance_id → automation_instances.id ON DELETE CASCADE (a run has no
                    meaning once its instance is gone).
    """

    __tablename__ = "automation_runs"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("trigger", AutomationTrigger),
            name="ck_automation_runs_trigger",
        ),
        sa.CheckConstraint(
            sql_in("status", AutomationRunStatus),
            name="ck_automation_runs_status",
        ),
        sa.Index("ix_automation_runs_instance_started", "instance_id", sa.text("started_at DESC")),
        # Migration 0100. `get_automation_runs_summary` filters by `started_at`
        # alone (no `instance_id` predicate), which the index above can't
        # serve since its leading column isn't in that WHERE clause.
        sa.Index("ix_automation_runs_started_at", sa.text("started_at DESC")),
        sa.CheckConstraint(
            "NOT (retry_of_run_id IS NOT NULL AND continue_of_run_id IS NOT NULL)",
            name="ck_automation_runs_one_rerun_link",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    instance_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_instances.id", ondelete="CASCADE"),
        nullable=False,
    )
    trigger = sa.Column(sa.Text, nullable=False)
    started_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    finished_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    status = sa.Column(sa.Text, nullable=False)
    token_usage = sa.Column(JSONB, nullable=True)
    error = sa.Column(sa.Text, nullable=True)
    # Migration 0151: how many of the run's AI steps ended on the
    # model's output limit — each kept its partial output (it flowed on); the
    # Recent runs row shows a "cut off" warning when this is above zero.
    cut_off_steps = sa.Column(sa.Integer, nullable=False, server_default="0")
    # Migration 0154: the code a FAILED run ended with, one of
    # `backend.constants.ERROR_CODE_RETRYABLE`'s keys (what ↻ Retry and
    # Continue decide by); NULL on a run that did not fail or failed before
    # this column existed.
    error_code = sa.Column(sa.Text, nullable=True)
    # Set on a run started by ↻ Retry (`retry_of_run_id`) or
    # Continue (`continue_of_run_id`) of an earlier failed run; at most one.
    # SET NULL: the source run is reaped with its instance's history, the new
    # run stays.
    retry_of_run_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("automation_runs.id", ondelete="SET NULL"), nullable=True
    )
    continue_of_run_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("automation_runs.id", ondelete="SET NULL"), nullable=True
    )

    instance = relationship("AutomationInstance", back_populates="runs")
    deliveries = relationship(
        "AutomationRunDelivery",
        back_populates="run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AutomationRunDelivery(Base):
    """Which delivery conversation(s) one ``AutomationRun`` posted to (migration 0090) — backs the
    sidebar's per-run "Deliveries" thread list, the piece ``ConversationSummary.automation_id``
    alone could never express: that column, on its own, only ever reflected the
    always-on MONITORING thread (``Automation.conversation_id`` /
    ``AutomationInstance.conversation_id``), never a ``per_run`` delivery
    conversation (see ARCHITECTURE.md's "Automations" section).

    now written for every ``delivery/chat`` dispatch**
    (``graph_runner.py``'s ``_default_step_executor``, both ``per_run`` AND
    ``single`` conversation modes — never for ``delivery/webhook``, which
    has no conversation to record) and read by
    ``backend.services.conversations.list_conversations`` to populate
    ``ConversationSummary.automation_id``/``automation_run_id`` for a
    delivery thread (see that function's own docstring for the ranked-
    subquery shape a reused "single"-mode conversation needs). The own
    backfill wrote zero rows here — there is no historical per-run delivery
    data to reconstruct (``automation_steps.delivery_conversation_id``
    recorded only the reused ``single``-mode thread, never a per-run list).

    ``UNIQUE(run_id, step_id, conversation_id)`` — a given run cannot record
    the same (delivery step, conversation) delivery twice; it does not limit
    a run to one delivery overall (a graph may have N delivery steps, and —
    once ``per_run`` mode is written here — the same delivery step could in
    principle post to more than one conversation across different runs, one
    row per run).

    FK semantics:
      run_id          → automation_runs.id  ON DELETE CASCADE (dies with
                        its run).
      step_id         → automation_steps.id ON DELETE CASCADE (dies with
                        its delivery step — matches every other per-step
                        sidecar in this module).
      conversation_id → conversations.id    ON DELETE CASCADE (unlike every
                        other conversation FK in this module, which is
                        SET NULL so the parent survives a reaped
                        conversation — a delivery record with no
                        conversation to point at has nothing left to say;
                        CASCADE here mirrors ``messages.conversation_id``'s
                        own posture rather than ``Automation.conversation_id``'s).
    """

    __tablename__ = "automation_run_deliveries"
    __table_args__ = (
        sa.UniqueConstraint(
            "run_id",
            "step_id",
            "conversation_id",
            name="uq_automation_run_deliveries_run_step_conversation",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    step_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_steps.id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    run = relationship("AutomationRun", back_populates="deliveries")


class AutomationRunState(Base):
    """What a FAILED automation run keeps for ↻ Retry and Continue (migration 0154): one row per
    run, written when the run fails with a retryable code, purged by the housekeeping reaper after
    ``AUTOMATION_RUN_STATE_RETENTION_DAYS`` (the buttons go away with it).
    Every blob is JSON encrypted with the automation OWNER's key
    (``backend.services._conversations_crypto``), like ``messages.content``.

    ``input_context`` — a webhook run's incoming request (the run's
    ``extra_context``), replayed by Retry and Continue; NULL for a scheduled
    or manual run. ``step_outputs`` — the outputs of the top-level steps that
    finished, keyed by step id, so Continue keeps them. ``failed_step`` — the
    failed AI step's id and its ``ResumeState`` (the calls it made, with
    the results the model was sent, plus the write record and repeat
    digests). ``writes`` — the writes the run made (deliveries and mutating
    tool calls, as labels) for the Retry warning; ``wrote`` is the same fact
    in clear, so the run listing needs no decryption. ``graph_fingerprint``
    — a hash of the graph the run executed: Continue is offered only while
    the automation (or blueprint instance) still has it.
    ``trigger_step_id`` — the trigger step that rooted the run.

    FK: ``run_id`` -> ``automation_runs.id`` ON DELETE CASCADE."""

    __tablename__ = "automation_run_states"
    __table_args__ = (sa.Index("ix_automations_run_states_stored_at", "stored_at"),)

    run_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    trigger_step_id = sa.Column(UUID(as_uuid=True), nullable=True)
    input_context = sa.Column(sa.LargeBinary, nullable=True)
    step_outputs = sa.Column(sa.LargeBinary, nullable=True)
    failed_step_id = sa.Column(UUID(as_uuid=True), nullable=True)
    failed_step = sa.Column(sa.LargeBinary, nullable=True)
    # The persona that made the failed step's stored calls (clear): Continue is
    # offered only while the step would still run as it.
    failed_persona_id = sa.Column(UUID(as_uuid=True), nullable=True)
    writes = sa.Column(sa.LargeBinary, nullable=True)
    wrote = sa.Column(sa.Boolean, nullable=False, server_default=sa.text("false"))
    graph_fingerprint = sa.Column(sa.Text, nullable=False)
    stored_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class AutomationStepToolApproval(Base):
    """An employee's approval, for one step of their OWN automation, of one tool the
    step may call although it writes or asks.

    Nobody can click Approve in an unattended run, so a tool that writes (mutating
    or unclassified) or asks before running is called in a step only if its owner
    approved it for THAT step when they built it. Keyed ``(instance step, server,
    tool)`` since migration 0198: each enabler of a template will hold
    their own. The row goes with its instance step and with its server;
    ``approved_by`` is the owner who approved. Approving and clearing are audited
    (``audit_admin_actions``, ``automation_step_tools_approved``). A step's approvals
    are cleared when the step changes. Admin blueprint steps carry none: they
    stay capped read-only.
    """

    __tablename__ = "automation_step_tool_approvals"

    instance_step_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_instance_steps.id", ondelete="CASCADE"),
        primary_key=True,
    )
    mcp_server_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    mcp_tool = sa.Column(sa.Text, primary_key=True)
    approved_by = sa.Column(UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"))
    approved_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
