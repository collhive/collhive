"""Re-run the persona backfill (adopt orphan groups' personas rows
ONLY) + extend the audit action CHECK with persona_granted/persona_revoked.

Revision ID: 0087
Revises: 0086
Create Date: 2026-09-02

Two independent, unrelated fixes bundled in one migration because both are
one-line-of-reasoning prerequisites for the Access page:

1. **Re-run the 0085 ``personas`` backfill — closing a real hole in the
   1:1 persona<->skill_group invariant.** the migration 0085 backfilled a
   ``personas`` row for every ``skill_group`` that existed AT THAT TIME, and
   the ``services.personas.create_persona`` creates its own group+persona
   pair together going forward — but the THIRD entry point,
   ``services.skill_groups.create_skill_group`` (the legacy
   ``POST /api/admin/skill-groups`` surface, still live and still used by
   the Skills page's "New Group" modal), was never updated to create a
   matching persona. Any group created through that surface between
   migration 0085 landing and the code fix (shipped in the same commit as
   this migration — see ``backend/services/skill_groups.py``) has NO
   persona row. Under the persona-keyed Access page, such a group is
   invisible and ungrantable — a real regression the "personas are just a
   view over groups" premise depended on not existing.

   The fix here re-runs exactly the ``personas`` half of migration 0085's
   own backfill SQL, verbatim: an idempotent ``INSERT ... SELECT ... WHERE
   NOT EXISTS``, so on a database where nothing is missing this inserts
   zero rows; on one with orphan groups it adopts them, converging every
   skill_group on the same 1:1 invariant migration 0085 established for
   the rows that existed at its own revision.

   **The ``persona_skills`` half of 0085's backfill is deliberately NOT
   re-run here.** A migration re-running that
   backfill cannot distinguish "this skill was never attached to its
   group's persona" (a genuine gap, safe to adopt) from "this skill WAS
   attached and an admin explicitly detached it via
   ``services.personas.detach_skill_from_persona``" (a deliberate
   action) — ``persona_skills`` carries no tombstone/soft-delete row for a
   detach, only its absence, which is indistinguishable from "never
   attached" by any query this migration could write. Re-running it silently undoes every detach ever
   performed between 0085 landing and this migration running — reachable
   and reproduced: attach a skill's group's own persona, detach it via
   the UI/API (down to 0 attachments), then run this migration — the
   attachment reappears. The group<->persona 1:1 invariant this migration
   exists to restore has no equivalent "detach" concept (a skill_group's
   OWNERSHIP of a skill, via ``skills.group_id``, is not something
   an admin can sever independently of the skill itself), so only the
   ``personas`` half is safe to replay.

2. **Extend ``ck_audit_admin_actions_action_type``** with
   ``persona_granted``/``persona_revoked`` — the two new
   ``AdminActionType`` values the persona-grant surface writes (see
   ``backend/services/rbac.py::grant_persona``/``revoke_persona``), so the
   audit trail for a persona grant/revoke reads in persona terms rather
   than falling back to the group-level ``rbac_confirmed``. Mirrors
   migration 0086's own pattern (itself mirroring 0057) exactly.

Downgrade
---------
Restores the pre-0087 CHECK (drops the two new values — this will fail if
any row already carries them, same caveat every CHECK-narrowing downgrade
in this repo carries). The backfill itself is NOT reversed on downgrade —
consistent with 0085's own "schema round-trips, data may not" downgrade
posture: the rows adopted here are exactly the rows 0085 would have
adopted had it run after they were created, so there is nothing incorrect
to roll back.
"""

import logging

import sqlalchemy as sa
from alembic import op

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_SKILL_GROUPS = "skill_groups"
_PERSONAS = "personas"

_ACTION_TABLE = "audit_admin_actions"
_ACTION_CONSTRAINT = "ck_audit_admin_actions_action_type"

# Full set as of migration 0086 (the last migration to touch this CHECK).
_ACTION_VALUES_OLD = (
    "skill_drafted",
    "skill_confirmed",
    "rbac_suggested",
    "rbac_confirmed",
    "mcp_discovered",
    "config_fix_applied",
    "agent_draft",
    "provider_deleted",
    "model_created",
    "model_updated",
    "model_deleted",
    "wrapper_created",
    "wrapper_updated",
    "wrapper_deleted",
    "wrapper_discovery_drafted",
    "wrapper_operation_tested",
    "role_created",
    "role_updated",
    "role_deleted",
    "local_server_created",
    "local_server_updated",
    "local_server_deleted",
    "local_server_tools_promoted",
    "chat_policy_updated",
    "automation_block_created",
    "automation_block_updated",
    "automation_block_deleted",
    "persona_created",
    "persona_updated",
    "persona_deleted",
    "persona_skill_attached",
    "persona_skill_detached",
)
_ACTION_VALUES_NEW = _ACTION_VALUES_OLD + (
    "persona_granted",
    "persona_revoked",
)


def _check_expr(values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"action_type IN ({quoted})"


def _backfill(conn: sa.engine.Connection) -> int:
    """The ``personas`` half of migration 0085's own ``_backfill``,
    verbatim — see this module's docstring for why the ``persona_skills``
    half is deliberately NOT replayed here: a
    migration cannot tell "never attached" apart from "detached on
    purpose", and re-running it would silently undo every
    ``detach_skill_from_persona`` call made before this migration runs.
    """
    personas_result = conn.execute(
        sa.text(
            f"""
            INSERT INTO {_PERSONAS}
                (id, skill_group_id, name, description, icon_url, model_id,
                 backup_model_id, created_at, updated_at)
            SELECT
                gen_random_uuid(),
                sg.id,
                COALESCE(sg.persona_name, sg.name),
                sg.persona_description,
                sg.persona_icon_url,
                sg.subagent_model_id,
                sg.subagent_backup_model_id,
                now(),
                now()
            FROM {_SKILL_GROUPS} sg
            WHERE NOT EXISTS (
                SELECT 1 FROM {_PERSONAS} p WHERE p.skill_group_id = sg.id
            )
            RETURNING id
            """
        )
    )
    return personas_result.rowcount


def upgrade() -> None:
    conn = op.get_bind()
    personas_created = _backfill(conn)
    logger.warning(
        "persona invariant re-backfill (0087): adopted %s orphan skill_group(s) "
        "into personas (persona_skills is NOT re-backfilled here — see the "
        "migration's own docstring).",
        personas_created,
    )

    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_NEW),
    )


def downgrade() -> None:
    op.drop_constraint(_ACTION_CONSTRAINT, _ACTION_TABLE, type_="check")
    op.create_check_constraint(
        _ACTION_CONSTRAINT,
        _ACTION_TABLE,
        _check_expr(_ACTION_VALUES_OLD),
    )
