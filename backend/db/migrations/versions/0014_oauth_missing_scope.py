"""Extend audit_oauth_events CHECK constraint to include oauth_missing_scope_observed."""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

_OLD_VALUES = (
    "'consent_initial', 'consent_renewal', 'consent_scope_expansion', "
    "'consent_declined', 'token_disconnected', 'token_refresh_failed'"
)
_NEW_VALUES = _OLD_VALUES + ", 'oauth_missing_scope_observed'"
_CONSTRAINT = "audit_oauth_events_event_type_check"


def upgrade() -> None:
    op.execute(f"ALTER TABLE audit_oauth_events DROP CONSTRAINT {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE audit_oauth_events ADD CONSTRAINT {_CONSTRAINT}"
        f" CHECK (event_type IN ({_NEW_VALUES}))"
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE audit_oauth_events DROP CONSTRAINT {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE audit_oauth_events ADD CONSTRAINT {_CONSTRAINT}"
        f" CHECK (event_type IN ({_OLD_VALUES}))"
    )
