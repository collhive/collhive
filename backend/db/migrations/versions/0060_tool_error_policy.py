"""Tool-error policy: admin-configurable retry behaviour for failed tool calls.

Revision ID: 0060
Revises: 0059
Create Date: 2026-07-14

Changes:
  1. Adds ``system_config.tool_error_policy TEXT NOT NULL DEFAULT 'retry_read_only'``,
     CHECK-constrained to the closed set defined by ``ToolErrorPolicy`` in
     ``backend/db/constants.py``: ``terminate`` | ``retry_read_only`` | ``retry_all``.
     Governs how ``GroupSubagent._execute_skill_call`` reacts to a failed tool
     dispatch — terminate the turn, retry only read-only (``skills.mutating =
     false``) skills, or retry any skill. See ARCHITECTURE.md
     "Tool-error policy (Designed)".

  2. Extends the ``ck_audit_trace_events_event_type`` CHECK constraint on
     ``audit_trace_events`` to add ``step_limit_reached`` — emitted when a
     multi-step turn is cut off by ``MAX_TOOL_CALLS_PER_TURN`` before finishing.

  Backend-only: no admin API / admin UI in this migration (that is separate).

  Reversible: downgrade drops the system_config column + CHECK and reverts the
  trace-event CHECK to its pre-0060 value set.
"""

import sqlalchemy as sa
from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None

# ---------------------------------------------------------------------------
# system_config — tool_error_policy column + CHECK
# ---------------------------------------------------------------------------

_SYSTEM_CONFIG = "system_config"
_POLICY_COL = "tool_error_policy"
_POLICY_CHECK = "ck_system_config_tool_error_policy"
_POLICY_DEFAULT = "retry_read_only"
_POLICY_VALUES = ("terminate", "retry_read_only", "retry_all")

# ---------------------------------------------------------------------------
# audit_trace_events — event_type CHECK
# ---------------------------------------------------------------------------

_TRACE_TABLE = "audit_trace_events"
_TRACE_CONSTRAINT = "ck_audit_trace_events_event_type"

# Full set of values after 0056 (which added autonomy_denied).
_TRACE_OLD_VALUES = (
    "group_routed",
    "clarification_requested",
    "rbac_check",
    "rbac_denied",
    "skill_selected",
    "identity_proxied",
    "tool_called",
    "tool_result",
    "response_synthesized",
    "error",
    "direct_answer",
    "llm_retrying",
    "llm_fallback",
    "llm_request_payload",
    "llm_response_payload",
    "output_validation_retry",
    "policy_blocked",
    "autonomy_denied",
)
_TRACE_NEW_VALUES = _TRACE_OLD_VALUES + ("step_limit_reached",)


def _in_expr(column: str, values: tuple) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({csv})"


def upgrade() -> None:
    # 1. tool_error_policy column + CHECK on system_config.
    op.add_column(
        _SYSTEM_CONFIG,
        sa.Column(
            _POLICY_COL,
            sa.Text(),
            nullable=False,
            server_default=sa.text(f"'{_POLICY_DEFAULT}'"),
        ),
    )
    op.create_check_constraint(_POLICY_CHECK, _SYSTEM_CONFIG, _in_expr(_POLICY_COL, _POLICY_VALUES))

    # 2. Extend trace event type CHECK to include step_limit_reached.
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_NEW_VALUES)})"
    )


def downgrade() -> None:
    # 2. Revert trace event type CHECK.
    op.execute(f'ALTER TABLE "{_TRACE_TABLE}" DROP CONSTRAINT "{_TRACE_CONSTRAINT}"')
    op.execute(
        f'ALTER TABLE "{_TRACE_TABLE}" ADD CONSTRAINT "{_TRACE_CONSTRAINT}" '
        f"CHECK ({_in_expr('event_type', _TRACE_OLD_VALUES)})"
    )

    # 1. Drop tool_error_policy CHECK + column.
    op.drop_constraint(_POLICY_CHECK, _SYSTEM_CONFIG, type_="check")
    op.drop_column(_SYSTEM_CONFIG, _POLICY_COL)
