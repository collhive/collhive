import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from backend.db.base import Base
from backend.db.constants import NOW


class ApiWrapperOperationTest(Base):
    """Append-only health-check log for wrapper operation tests.

    NOT a tamper-evident audit table — it uses pruning (max 10 per op) to bound
    storage. The TRUE admin-action audit row goes in audit_admin_actions via
    write_admin_action. No update/delete methods exposed.
    """

    __tablename__ = "api_wrapper_operation_tests"
    __table_args__ = (sa.CheckConstraint("status IN ('success', 'failed')", name="ck_test_status"),)

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    wrapper_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("api_wrappers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_name = sa.Column(sa.Text, nullable=False)
    tested_by_user_id = sa.Column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    tested_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    status = sa.Column(sa.Text, nullable=False)
    latency_ms = sa.Column(sa.Integer, nullable=True)
    response_summary = sa.Column(JSONB, nullable=True)
    error_message = sa.Column(sa.Text, nullable=True)


class ApiWrapper(Base):
    __tablename__ = "api_wrappers"
    __table_args__ = (
        sa.CheckConstraint(
            "transport IN ('http', 'cli_subprocess')", name="api_wrappers_transport_check"
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    transport = sa.Column(sa.Text, nullable=False)
    base_config = sa.Column(JSONB, nullable=False)
    token_injection = sa.Column(JSONB, nullable=False)
    operations = sa.Column(JSONB, nullable=False, default=list)
    cli_extra_env = sa.Column(JSONB, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
