"""widen agent_trace_events event_type check constraint

Revision ID: 0003
Revises: 0002
Create Date: 2026-04-24

"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_NEW_VALUES = (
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
)
_OLD_VALUES = (
    "group_routed",
    "tool_called",
    "tool_result",
    "rbac_check",
    "clarification_requested",
    "error",
)


def _check_expr(values: tuple[str, ...]) -> str:
    csv = ", ".join(f"'{v}'" for v in values)
    return f"event_type IN ({csv})"


def upgrade() -> None:
    op.drop_constraint("ck_agent_trace_events_event_type", "agent_trace_events", type_="check")
    op.create_check_constraint(
        "ck_agent_trace_events_event_type",
        "agent_trace_events",
        _check_expr(_NEW_VALUES),
    )


def downgrade() -> None:
    op.drop_constraint("ck_agent_trace_events_event_type", "agent_trace_events", type_="check")
    op.create_check_constraint(
        "ck_agent_trace_events_event_type",
        "agent_trace_events",
        _check_expr(_OLD_VALUES),
    )
