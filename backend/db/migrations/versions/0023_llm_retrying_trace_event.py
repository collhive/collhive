"""Extend agent_trace_events event_type CHECK with llm_retrying."""

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_agent_trace_events_event_type"
_TABLE = "agent_trace_events"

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
)
_NEW_VALUES = _OLD_VALUES + ("llm_retrying",)


def _check_expr(values: tuple) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"event_type IN ({csv})"


def upgrade() -> None:
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CONSTRAINT} CHECK ({_check_expr(_NEW_VALUES)})"
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CONSTRAINT} CHECK ({_check_expr(_OLD_VALUES)})"
    )
