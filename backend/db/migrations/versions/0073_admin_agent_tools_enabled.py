"""Admin agent tool-calling toggle.

Revision ID: 0073
Revises: 0072
Create Date: 2026-08-02

Adds ``system_config.admin_agent_tools_enabled BOOLEAN NOT NULL DEFAULT
false``. Governs whether ``AdminAgent.run`` (``backend/admin_agent/agent.py``)
registers the Admin Control read-only tool registry as a native
pydantic-ai tool loop, or runs its pre-existing structured-output-only path.

Default OFF is load-bearing: the AdminAgent's behavior must stay byte-for-byte
unchanged for every existing deployment until an admin explicitly opts in.

Backend-only: no other schema change. Admin API exposure (SystemConfigPatch /
SystemConfigResponse) is a separate, non-migration code change in this same
slice.

Reversible: downgrade drops the column.
"""

import sqlalchemy as sa
from alembic import op

revision = "0073"
down_revision = "0072"
branch_labels = None
depends_on = None

_SYSTEM_CONFIG = "system_config"
_COLUMN = "admin_agent_tools_enabled"


def upgrade() -> None:
    op.add_column(
        _SYSTEM_CONFIG,
        sa.Column(
            _COLUMN,
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column(_SYSTEM_CONFIG, _COLUMN)
