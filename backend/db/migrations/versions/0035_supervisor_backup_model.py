"""Add supervisor_backup_model_id to system_config; extend trace event type CHECK with llm_fallback."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_agent_trace_events_event_type"
_TABLE = "agent_trace_events"

# Values from the live constraint after migration 0023 (llm_retrying was the last addition).
_OLD_VALUES = (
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
)
_NEW_VALUES = _OLD_VALUES + ("llm_fallback",)


def _check_expr(values: tuple) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"event_type IN ({csv})"


def upgrade() -> None:
    # 1. Add the backup model column to system_config.
    op.add_column(
        "system_config",
        sa.Column(
            "supervisor_backup_model_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_models.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    # 2. Extend the trace event type CHECK constraint to include llm_fallback.
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CONSTRAINT} CHECK ({_check_expr(_NEW_VALUES)})"
    )


def downgrade() -> None:
    # Reverse the CHECK extension.
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CONSTRAINT} CHECK ({_check_expr(_OLD_VALUES)})"
    )

    # Drop the backup model column.
    op.drop_column("system_config", "supervisor_backup_model_id")
