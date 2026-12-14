"""Rename governance tables to descriptive audit_* names.

Revision ID: 0044
Revises: 0043
Create Date: 2026-06-18

Renames:
  audit_events               -> audit_tool_calls
  agent_trace_events         -> audit_trace_events
  admin_actions              -> audit_admin_actions
  admin_action_resolutions   -> audit_admin_action_resolutions

Also renames all associated named constraints (CHECK, UNIQUE, FK, PK) so
Postgres catalogue names stay in sync with the new table names.
"""

from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _rename_table_and_constraints(
    old_table: str,
    new_table: str,
    constraint_renames: list[tuple[str, str]],
) -> None:
    """Rename a table then rename any named constraints on the new table name."""
    op.rename_table(old_table, new_table)
    for old_name, new_name in constraint_renames:
        op.execute(f'ALTER TABLE "{new_table}" RENAME CONSTRAINT "{old_name}" TO "{new_name}"')


def _rename_table_and_constraints_reverse(
    new_table: str,
    old_table: str,
    constraint_renames: list[tuple[str, str]],
) -> None:
    """Reverse: rename the constraints back first (table is still new_table), then rename table."""
    for old_name, new_name in constraint_renames:
        # At downgrade time the table is still named new_table but constraints
        # were already renamed to new_name during upgrade — reverse them.
        op.execute(f'ALTER TABLE "{new_table}" RENAME CONSTRAINT "{new_name}" TO "{old_name}"')
    op.rename_table(new_table, old_table)


# ---------------------------------------------------------------------------
# Rename specs
# Each tuple is (old_constraint_name, new_constraint_name).
# Includes: named CHECK/UNIQUE constraints + auto-named PK/FK constraints.
# ---------------------------------------------------------------------------

# audit_events -> audit_tool_calls
_AUDIT_EVENTS_CONSTRAINTS = [
    # named CHECK
    ("ck_audit_events_status", "ck_audit_tool_calls_status"),
    # auto-named PK
    ("audit_events_pkey", "audit_tool_calls_pkey"),
    # auto-named FKs (user_id, supervisor_model_id, subagent_model_id, conversation_id)
    ("audit_events_user_id_fkey", "audit_tool_calls_user_id_fkey"),
    ("audit_events_supervisor_model_id_fkey", "audit_tool_calls_supervisor_model_id_fkey"),
    ("audit_events_subagent_model_id_fkey", "audit_tool_calls_subagent_model_id_fkey"),
    ("audit_events_conversation_id_fkey", "audit_tool_calls_conversation_id_fkey"),
]

# agent_trace_events -> audit_trace_events
# Note: the audit_event_id FK was dropped in migration 0005 (to allow inserting trace
# events before the parent audit_events row exists); only PK + CHECK remain.
_AGENT_TRACE_CONSTRAINTS = [
    # named CHECK
    ("ck_agent_trace_events_event_type", "ck_audit_trace_events_event_type"),
    # auto-named PK
    ("agent_trace_events_pkey", "audit_trace_events_pkey"),
]

# admin_actions -> audit_admin_actions
_ADMIN_ACTIONS_CONSTRAINTS = [
    # named CHECKs
    ("ck_admin_actions_status", "ck_audit_admin_actions_status"),
    ("ck_admin_actions_action_type", "ck_audit_admin_actions_action_type"),
    # auto-named PK
    ("admin_actions_pkey", "audit_admin_actions_pkey"),
    # auto-named FKs (admin_user_id, agent_trace_id)
    ("admin_actions_admin_user_id_fkey", "audit_admin_actions_admin_user_id_fkey"),
    ("admin_actions_agent_trace_id_fkey", "audit_admin_actions_agent_trace_id_fkey"),
]

# admin_action_resolutions -> audit_admin_action_resolutions
_ADMIN_ACTION_RESOLUTIONS_CONSTRAINTS = [
    # named CHECK + UNIQUE
    ("ck_admin_action_resolutions_resolution", "ck_audit_admin_action_resolutions_resolution"),
    ("uq_admin_action_resolutions_action_id", "uq_audit_admin_action_resolutions_action_id"),
    # auto-named PK
    ("admin_action_resolutions_pkey", "audit_admin_action_resolutions_pkey"),
    # auto-named FK (action_id -> audit_admin_actions.id)
    ("admin_action_resolutions_action_id_fkey", "audit_admin_action_resolutions_action_id_fkey"),
]


def upgrade() -> None:
    # Rename leaf tables first (no dependents referencing them by FK target name
    # change; Postgres FK references track OIDs not names, so order only matters
    # for op.rename_table idempotency — do deepest dependents last so we rename
    # the target before the referencing table).

    # 1. audit_events (no FK deps from other renamed tables yet)
    _rename_table_and_constraints(
        "audit_events",
        "audit_tool_calls",
        _AUDIT_EVENTS_CONSTRAINTS,
    )

    # 2. agent_trace_events (FK -> audit_events, now audit_tool_calls)
    _rename_table_and_constraints(
        "agent_trace_events",
        "audit_trace_events",
        _AGENT_TRACE_CONSTRAINTS,
    )

    # 3. admin_actions (FK -> agent_trace_events, now audit_trace_events)
    _rename_table_and_constraints(
        "admin_actions",
        "audit_admin_actions",
        _ADMIN_ACTIONS_CONSTRAINTS,
    )

    # 4. admin_action_resolutions (FK -> admin_actions, now audit_admin_actions)
    _rename_table_and_constraints(
        "admin_action_resolutions",
        "audit_admin_action_resolutions",
        _ADMIN_ACTION_RESOLUTIONS_CONSTRAINTS,
    )

    # Rename the timestamp index on audit_tool_calls
    op.execute('ALTER INDEX "ix_audit_events_timestamp" RENAME TO "ix_audit_tool_calls_timestamp"')


def downgrade() -> None:
    # Reverse the index rename first
    op.execute('ALTER INDEX "ix_audit_tool_calls_timestamp" RENAME TO "ix_audit_events_timestamp"')

    # Reverse in opposite order (deepest dependent first)
    # 4. audit_admin_action_resolutions -> admin_action_resolutions
    _rename_table_and_constraints_reverse(
        "audit_admin_action_resolutions",
        "admin_action_resolutions",
        _ADMIN_ACTION_RESOLUTIONS_CONSTRAINTS,
    )

    # 3. audit_admin_actions -> admin_actions
    _rename_table_and_constraints_reverse(
        "audit_admin_actions",
        "admin_actions",
        _ADMIN_ACTIONS_CONSTRAINTS,
    )

    # 2. audit_trace_events -> agent_trace_events
    _rename_table_and_constraints_reverse(
        "audit_trace_events",
        "agent_trace_events",
        _AGENT_TRACE_CONSTRAINTS,
    )

    # 1. audit_tool_calls -> audit_events
    _rename_table_and_constraints_reverse(
        "audit_tool_calls",
        "audit_events",
        _AUDIT_EVENTS_CONSTRAINTS,
    )
