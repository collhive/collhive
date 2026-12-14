"""Pydantic schemas for the admin blueprint-AUTHORING API.

Deliberately a SEPARATE schema family from ``backend/schemas/automations.py``'s
``AutomationOut``/``BlueprintOut`` — not a variant of them. Those are
INSTANCE-centric by design (``AutomationOut.instance_id``/``enabled``/
``status``/``last_run_at`` are all non-optional, sourced from the caller's
own ``AutomationInstance`` row — see ``backend/services/_automations_shared.py::
automation_out``'s docstring), which is exactly right for a user's own
automation or a caller's view of a blueprint they may have enabled. An
admin authoring a blueprint has no instance of their own (an admin doesn't
"enable" the blueprints they write — a blueprint can have zero, one, or many
enablers, none of them the authoring admin) — there is no ``enabled``/
``status``/``last_run_at``/``instance_id`` to report for the surface these
schemas back. Reusing the instance-shaped schemas here would mean inventing
a fake instance or making every one of those fields optional everywhere,
which would blur the real invariant ``AutomationOut`` currently documents.

Graph SAVE/VALIDATE request and issue-reporting shapes ARE reused verbatim
from ``backend/schemas/automations.py`` (``AutomationGraphSave``,
``GraphValidationIssue``, ``GraphValidateResponse``) — the wire contract for
"here is a candidate graph, tell me what's wrong with it" has nothing
instance-specific about it, so there is no reason for a second copy.

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline: fastapi export-openapi -> packages/types/schema/openapi.json ->
@hey-api/openapi-ts -> packages/types/generated/. Never hand-edit the
generated output — change these Pydantic models instead.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, computed_field, model_validator

from backend.schemas.automations import AutomationGraphSave, BlockedWriteTool
from backend.schemas.cron_schedule import scheduled_step_summary

# The retired field (migration 0118). Refused by
# name rather than ignored like other unknown keys, so a client written
# against the API learns the switch is gone instead of losing its value
# silently — the same posture as ``skills.routing_description`` (0117).
RETIRED_PERSONA_TOOLS = "persona_tools"


def _reject_persona_tools(data: object) -> object:
    if isinstance(data, dict) and RETIRED_PERSONA_TOOLS in data:
        raise ValueError(
            "persona_tools was removed: every blueprint's "
            "AI steps run as the persona through which the owner reaches it, with that "
            "persona's tools — omit the field"
        )
    return data


class BlueprintAdminCreate(BaseModel):
    """Create body for ``POST /api/admin/automation-blueprints``.

    Creates an EMPTY blueprint (``published=False``, zero steps/edges/
    paths) — the graph itself is composed afterward via
    ``PUT .../{id}/graph`` (the same two-step "create the shell, then
    configure it" shape the admin Blocks/Skills surfaces already use; see
    this module's own docstring for why the graph-save endpoints are not
    folded into this call).

    ``min_length=1`` guards the blank name: without it, ``display_name: ""``
    was accepted and produced a real, blank-named blueprint (a genuine
    201, confirmed against the live route) — a pydantic-level 422 here is
    cheaper and more honest than a service-level check for a field the
    schema already knows is required.
    """

    display_name: str = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _no_persona_tools(cls, data: object) -> object:
        return _reject_persona_tools(data)


class BlueprintGraphSave(AutomationGraphSave):
    """``AutomationGraphSave`` plus two admin-only escape hatches, both
    gating a ``trigger/webhook`` step change on a blueprint with live
    ``AutomationInstance`` rows — deliberately NOT added to
    ``AutomationGraphSave`` itself: the user composer's own private
    blueprints are always 1:1 owner:instance, so a user editing their OWN
    webhook trigger needs no such confirmation — this hazard is specific
    to a SHARED blueprint with enablers who are not the person editing it.

    ``confirm_trigger_webhook_removal``:
    deleting a ``trigger/webhook`` step cascades every existing enabler's
    inbound ``automation_trigger_webhooks`` credential away (``step_id``
    is ``ON DELETE CASCADE``) — silently revoking a URL a third party may
    be actively posting to. ``save_blueprint_graph`` refuses that with a
    409 unless this flag is explicitly ``true`` on the SAME request that
    removes the step; the refusal message names the affected instance
    count, and a confirmed removal is audited the same way
    (``confirmed_payload`` on the ``BLUEPRINT_UPDATED`` admin action names
    the removed step(s) and the affected instance count).

    ``confirm_trigger_webhook_addition``:
    the SYMMETRIC gap the removal flag's own fix left open — ADDING
    a ``trigger/webhook`` step to a blueprint with live instances used to
    mint no credential for any of them at all (only a brand-new enabler,
    from that point on, would ever get one), leaving every pre-existing
    enabler with a trigger that can never fire, silently and permanently
    (no error, no audit row — the exact "silent, permanent, third-party-
    visible" character the removal guard exists to prevent, just in the
    other direction). Refused with a 409 unless this flag is explicitly
    ``true`` on the SAME request that adds the step; when confirmed,
    ``save_blueprint_graph`` creates one ``automation_trigger_webhooks``
    row per existing instance PER NEW webhook-trigger step (no
    cap on how many a single save may add any more; see
    below) via the SAME ``mint_trigger_webhook`` helper ``enable_blueprint``
    uses for a brand-new enabler (one implementation, not a copy), and
    audits the affected instance count. Each such row's OWN minted secret
    is discarded at write time (there is nowhere for
    it to go from inside a blueprint-authoring save) — but is no longer a
    dead end: the pre-existing enabler can mint themselves a usable one via
    ``POST .../instance/webhook/rotate`` (extended to a
    per-step ``step_id`` param), which rotates THAT ONE row in
    place rather than requiring a destructive delete-instance +
    re-enable.

    **The
    underlying validator's former one-new-webhook-trigger-per-save cap was retired** —
    a single confirmed save may now add any number of new webhook-trigger
    steps, and one credential row is minted per (new step, existing
    instance) pair.
    """

    confirm_trigger_webhook_removal: bool = False
    confirm_trigger_webhook_addition: bool = False


class BlueprintAdminPatch(BaseModel):
    """Patch body for ``PATCH /api/admin/automation-blueprints/{id}`` —
    ``display_name`` (``exclude_unset``; omitted leaves it untouched). Never
    publish state — see ``publish``/``unpublish``.

    ``display_name`` stays typed ``str | None`` so the field can be
    OMITTED (``exclude_unset`` in the service leaves it untouched) — but an
    EXPLICIT ``null`` is rejected below: a blueprint
    always needs a non-blank name, and ``update_blueprint``'s bare
    ``setattr`` loop would otherwise write NULL straight into the NOT NULL
    ``automations.display_name`` column, surfacing as an unhandled 500
    (``IntegrityError`` — confirmed against the live route) rather than a
    clean 422. ``min_length=1`` on the non-None branch also rejects
    ``display_name: ""`` the same way ``BlueprintAdminCreate`` does.
    """

    display_name: str | None = Field(default=None, min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _no_persona_tools(cls, data: object) -> object:
        return _reject_persona_tools(data)

    @model_validator(mode="after")
    def _display_name_not_explicitly_nulled(self) -> BlueprintAdminPatch:
        if "display_name" in self.model_fields_set and self.display_name is None:
            raise ValueError("display_name must not be null — omit the field to leave it unchanged")
        return self


class BlueprintAdminStepOut(BaseModel):
    """One step of an admin blueprint's graph — deliberately leaner than
    ``AutomationStepOut`` (``backend/schemas/automations.py``): no
    ``next_run_at``/``delivery_conversation_id`` — per-INSTANCE runtime
    state this authoring surface has no instance to report.

    ``blocked_write_tools`` (the only preview
    field) is the admin side of the composer's safety preview: a blueprint
    has no owner, so it is computed for EVERY persona the blueprint is
    attached to (``persona_automations``) — the worst case, each
    persona-attached tool named with its persona — plus the step skill's
    declared tools."""

    id: UUID
    block_id: UUID
    role: str
    position: int
    params: dict[str, Any] = Field(default_factory=dict)
    output_key: str | None = None
    container_step_id: UUID | None = None

    @computed_field(  # type: ignore[prop-decorator]
        description=(
            "The plain-English summary of a scheduled trigger "
            "step's cron schedule; NULL otherwise (see AutomationStepOut)."
        )
    )
    @property
    def schedule_summary(self) -> str | None:
        return scheduled_step_summary(self.role, self.params)

    blocked_write_tools: list[BlockedWriteTool] = Field(
        default_factory=list,
        description=(
            'The step\'s "Writes" badge. The tools this step could call '
            "that write (mutating, or unclassified), named: the step skill's declared "
            "tools, plus - for an AI step - the tools every persona the blueprint is "
            "attached to attaches, each naming its persona (group by it). Informational: "
            "each employee who enables the blueprint approves them for their own instance, "
            "and an admin edit of the step clears those approvals. Empty when the step "
            "writes nothing."
        ),
    )


class BlueprintAdminEdgeOut(BaseModel):
    id: UUID
    from_step_id: UUID
    to_step_id: UUID
    outcome_key: str | None = None


class BlueprintAdminPathOut(BaseModel):
    id: UUID
    condition_step_id: UUID
    outcome_key: str
    name: str
    color: str
    when: str


class PersonaSkillReadinessIssue(BaseModel):
    """One persona the blueprint is attached to that does not offer a
    ``library_skill`` step's skill (permanent)
    — an instance reaching the blueprint through it
    refuses at run start (``persona_does_not_offer_skill``)."""

    persona_id: UUID
    persona_name: str
    step_id: UUID
    step_position: int = Field(description="0-based; the admin reads it as 'step N+1'.")
    block_name: str
    skill_id: UUID
    skill_name: str
    message: str = Field(
        description="'<persona> does not offer <skill> (step N, <block>)' — ready to show."
    )


class PersonaSkillReadiness(BaseModel):
    """Whether every persona a blueprint is attached to offers each of its
    ``library_skill`` steps' skills (the health
    marker the admin's "Needs attention" band reads): ``ready`` iff so, the
    predicate attach, graph save and publish enforce. A blueprint can still
    miss it — every admin blueprint was switched to persona runs by
    migration 0118 without a check — and a run that reaches it through a
    missing persona refuses at run start, naming the persona."""

    ready: bool
    issues: list[PersonaSkillReadinessIssue] = Field(default_factory=list)


_READINESS_DESCRIPTION = (
    "whether every persona this blueprint is attached "
    "to offers each library_skill step's skill — and, if not, which persona misses "
    "which step's skill. A run reaching the blueprint through a persona listed here "
    "refuses at run start (persona_does_not_offer_skill)."
)


class BlueprintAdminListItem(BaseModel):
    """One row of ``GET /api/admin/automation-blueprints``."""

    id: UUID
    display_name: str
    published: bool
    persona_skill_readiness: PersonaSkillReadiness = Field(description=_READINESS_DESCRIPTION)
    instance_count: int = Field(
        description="How many users currently have their own AutomationInstance of this blueprint."
    )
    enabled_instance_count: int = Field(
        description=(
            "Of `instance_count`, how many have `AutomationInstance.enabled=true` — "
            "the admin Overview's 'Active "
            "automations' metric needs this, not the raw total, since a soft-disabled "
            "instance (the row survives, `enabled=false`) is not 'active' by any "
            "reasonable reading. Additive — `instance_count`'s own existing meaning "
            "('has an instance at all, enabled or not') is unchanged for every other "
            "caller (the blueprint list/detail pages, the delete-blocked guard)."
        )
    )
    created_at: datetime
    updated_at: datetime
    writes: bool = Field(
        default=False,
        description=(
            "True when at least one AI step could call a write tool (a "
            "step's `blocked_write_tools` is not empty). The library row's \"Writes\" badge."
        ),
    )
    writes_blocked: bool = Field(
        default=False,
        description=(
            "`writes` while the workspace does not allow automations to write "
            "(Admin -> System): every step is read-only, so the library row shows the pill as "
            "blocked."
        ),
    )


class BlueprintAdminDetail(BaseModel):
    """Full admin blueprint detail — ``GET``/``POST``/``PATCH``/publish/
    unpublish/graph-save response shape."""

    id: UUID
    display_name: str
    published: bool
    persona_skill_readiness: PersonaSkillReadiness = Field(description=_READINESS_DESCRIPTION)
    instance_count: int
    enabled_instance_count: int
    created_at: datetime
    updated_at: datetime
    writes: bool = Field(
        default=False,
        description="Any step could call a write tool (see the list item).",
    )
    steps: list[BlueprintAdminStepOut] = Field(default_factory=list)
    edges: list[BlueprintAdminEdgeOut] = Field(default_factory=list)
    paths: list[BlueprintAdminPathOut] = Field(default_factory=list)

    model_config = {"from_attributes": True}
