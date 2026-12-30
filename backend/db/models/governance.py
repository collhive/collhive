import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from backend.db.base import Base
from backend.db.constants import (
    NOW,
    AdminActionStatus,
    AdminActionType,
    AdminResolutionStatus,
    AuditErrorPhase,
    AuditStatus,
    AuditStepStatus,
    AutomationTrigger,
    OauthEventType,
    TraceEventType,
    sql_in,
)


class AuditEvent(Base):
    """Immutable record of every employee tool call. Append-only — no UPDATE or DELETE."""

    __tablename__ = "audit_tool_calls"
    __table_args__ = (
        sa.CheckConstraint(sql_in("status", AuditStatus), name="ck_audit_tool_calls_status"),
        # Migration 0164: the Employee Tool Calls search's indexes.
        sa.Index("ix_audit_tool_calls_user_id_timestamp", "user_id", "timestamp"),
        # Migration 0167: every reader filters on one conversation
        # (and orders / ranges by time), so one composite, not index=True.
        sa.Index("ix_audit_tool_calls_conversation_id_timestamp", "conversation_id", "timestamp"),
        *(
            sa.Index(
                f"ix_audit_tool_calls_{col}_trgm",
                col,
                postgresql_using="gin",
                postgresql_ops={col: "gin_trgm_ops"},
            )
            for col in ("mcp_tool", "skill_name", "mcp_server")
        ),
        sa.CheckConstraint(
            f"automation_trigger IS NULL OR {sql_in('automation_trigger', AutomationTrigger)}",
            name="ck_audit_tool_calls_automation_trigger",
        ),
        sa.CheckConstraint(
            f"error_phase IS NULL OR {sql_in('error_phase', AuditErrorPhase)}",
            name="ck_audit_tool_calls_error_phase",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    timestamp = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW, index=True
    )
    user_id = sa.Column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False)
    user_role = sa.Column(sa.Text, nullable=False)
    skill_group = sa.Column(sa.Text, nullable=True)
    skill_name = sa.Column(sa.Text, nullable=True)
    supervisor_model_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("llm_models.id"), nullable=True
    )
    subagent_model_id = sa.Column(UUID(as_uuid=True), sa.ForeignKey("llm_models.id"), nullable=True)
    token_usage = sa.Column(JSONB, nullable=True)
    # Migration 0169: the cost snapshot, computed when the turn's
    # row is created (``backend.services.usage_cost``) and written in the SAME
    # INSERT - the table is append-only. ``cost_usd`` is the total of the
    # priced calls (NUMERIC, never float), ``cost_partial`` says some call had
    # no price or unmeasured usage, ``cost_details`` has one entry per counted
    # call. All NULL on a row written before the migration (prices unknown, no
    # backfill): it counts as partial in every total.
    cost_usd = sa.Column(sa.Numeric(18, 8), nullable=True)
    cost_partial = sa.Column(sa.Boolean, nullable=True)
    cost_details = sa.Column(JSONB, nullable=True)
    # Migration 0169: set on the row a Continue of a cut-off
    # answer writes, to that answer's FIRST audit row (the one its message
    # keeps) - so the answer's usage is the first turn plus every Continue.
    # No FK: nothing here may cascade into this append-only table.
    continues_audit_event_id = sa.Column(UUID(as_uuid=True), nullable=True, index=True)
    # Migration 0221: set, in the same INSERT, on the row an Answer check writes - the message
    # whose answer it reviewed. Such a row is not a turn or an attempt of any prompt: every
    # reader that walks a conversation's audit rows as attempts, and the audit statistics,
    # leave it out (``answer_check_message_id IS NULL``). No FK: this table is append-only.
    answer_check_message_id = sa.Column(UUID(as_uuid=True), nullable=True)
    # Migration 0223: true, in the same INSERT, on the row an "Improve my prompt" call writes
    # (and the guard call made for it). Like the Answer check's row it is nobody's turn or
    # attempt: the attempt readers and the turn-shaped statistics leave it out
    # (``prompt_improvement`` is false), the spend statistics keep it. The draft is stored
    # nowhere, so there is nothing to point at: a flag, not an id.
    prompt_improvement = sa.Column(
        sa.Boolean, nullable=False, server_default=sa.text("false"), default=False
    )
    # The display name at call time; ``mcp_server_id`` is the identity the
    # stats group by (migration 0142) — NULL for a deleted server,
    # a consulted persona's row, or an old row whose text matched nothing.
    mcp_server = sa.Column(sa.Text, nullable=True)
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey(
            "mcp_servers.id", ondelete="SET NULL", name="fk_audit_tool_calls_mcp_server_id"
        ),
        nullable=True,
        index=True,
    )
    mcp_tool = sa.Column(sa.Text, nullable=True)
    arguments = sa.Column(JSONB, nullable=True)
    response_summary = sa.Column(sa.Text, nullable=True)
    latency_ms = sa.Column(sa.Integer, nullable=True)
    status = sa.Column(sa.Text, nullable=False)
    # Migration 0199: what a failed turn failed with, written in
    # the INSERT (the table is append-only). ``error_code`` is the code the
    # ``turn_error`` trace row and the ``error`` frame carry; ``error_phase``
    # is ``AuditErrorPhase``; ``error_type`` is the exception's CLASS name.
    # Never the exception text (it can hold user data or a tool's echo of a
    # credential) - that stays in the log. NULL on every row that did not fail
    # that way and on every row written before the migration (no backfill).
    error_code = sa.Column(sa.Text, nullable=True)
    error_phase = sa.Column(sa.Text, nullable=True)
    error_type = sa.Column(sa.Text, nullable=True)
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Non-NULL when the tool was not executed by the backend directly.
    # 'local_relay' — dispatched via the Electron local-MCP relay; result is client-reported.
    # NULL — normal backend-executed call (native MCP or wrapper).
    dispatch_via = sa.Column(sa.Text, nullable=True)
    # Non-NULL when the turn was initiated by an automation run.
    # SET NULL on automation delete so audit history is retained without the FK.
    automation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # 'scheduled' | 'manual' — how the automation run was started.
    # NULL whenever automation_id is NULL (normal interactive turns).
    automation_trigger = sa.Column(sa.Text, nullable=True)
    # Migration 0090 — additive, nullable, unread by any code
    # yet. `automation_id` above is KEPT (still the live key everything
    # reads/writes); this column exists so a later slice can re-point audit
    # rows at the (blueprint, user) instance the call actually ran under,
    # without a second migration. SET NULL (not CASCADE): an instance being
    # deleted must not delete audit history, mirrors automation_id's own
    # SET NULL posture above.
    automation_instance_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("automation_instances.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )


class AuditToolCallStep(Base):
    """One row per individual tool call within a multi-step turn.

    Append-only — no UPDATE or DELETE. Child of ``audit_tool_calls`` (the turn
    stays one row per turn; each call the Subagent makes within that turn is a
    step here). Designed, NOT yet driven by the multi-step loop yet.

    ``audit_tool_call_id`` is a **soft link** — a plain indexed UUID with no DB
    foreign key, exactly like ``AgentTraceEvent.audit_event_id``. Step rows are
    written during the turn, but the parent ``audit_tool_calls`` row is only
    written in the turn's ``finally`` block, so an FK would fire before the
    parent exists (migration 0005 dropped precisely such an FK on the trace
    table). An orphan step row beats a missing one: a turn that crashes mid-loop
    must still leave a record of the calls that actually executed.
    """

    __tablename__ = "audit_tool_call_steps"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("status", AuditStepStatus), name="ck_audit_tool_call_steps_status"
        ),
        sa.UniqueConstraint(
            "audit_tool_call_id", "position", name="uq_audit_tool_call_steps_call_position"
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    audit_tool_call_id = sa.Column(UUID(as_uuid=True), nullable=False, index=True)
    position = sa.Column(sa.Integer, nullable=False)
    # NULL for a tool the persona attaches and called on its own — no skill
    # was involved (migration 0115).
    skill_name = sa.Column(sa.Text, nullable=True)
    skill_group = sa.Column(sa.Text, nullable=False)
    mcp_server = sa.Column(sa.Text, nullable=False)
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey(
            "mcp_servers.id", ondelete="SET NULL", name="fk_audit_tool_call_steps_mcp_server_id"
        ),
        nullable=True,
        index=True,
    )
    # The execution-environment session a call ran in (migration 0145): set by the environment
    # dispatch; NULL for every other call and
    # for environment calls written before the column existed.
    environment_session_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey(
            "environment_sessions.id",
            ondelete="SET NULL",
            name="fk_audit_tool_call_steps_environment_session_id",
        ),
        nullable=True,
        index=True,
    )
    mcp_tool = sa.Column(sa.Text, nullable=False)
    arguments = sa.Column(JSONB, nullable=True)
    dispatch_via = sa.Column(sa.Text, nullable=True)
    status = sa.Column(sa.Text, nullable=False)
    response_summary = sa.Column(sa.Text, nullable=False)
    latency_ms = sa.Column(sa.Integer, nullable=False)
    timestamp = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class AgentTraceEvent(Base):
    """Per-step trace for a single agent turn. Append-only — no UPDATE or DELETE."""

    __tablename__ = "audit_trace_events"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("event_type", TraceEventType), name="ck_audit_trace_events_event_type"
        ),
        # Migration 0145: the sandbox View page's "files in / out"
        # lookup by session id.
        # Migration 0201: every reader looks a turn's trace up by its audit row.
        sa.Index("ix_audit_trace_events_audit_event_id_sequence", "audit_event_id", "sequence"),
        sa.Index(
            "ix_audit_trace_events_env_file_session",
            sa.text("(payload->>'session_id')"),
            postgresql_where=sa.text(
                "event_type IN ('environment_file_in', 'environment_file_out')"
            ),
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    audit_event_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("audit_tool_calls.id"), nullable=False
    )
    sequence = sa.Column(sa.Integer, nullable=False)
    event_type = sa.Column(sa.Text, nullable=False)
    actor = sa.Column(sa.Text, nullable=False)
    payload = sa.Column(JSONB, nullable=True)
    timestamp = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class AdminAction(Base):
    """Immutable log of every Admin MCP Assistant action. Append-only — no UPDATE or DELETE."""

    __tablename__ = "audit_admin_actions"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("status", AdminActionStatus), name="ck_audit_admin_actions_status"
        ),
        sa.CheckConstraint(
            sql_in("action_type", AdminActionType), name="ck_audit_admin_actions_action_type"
        ),
        # The system's own rows (an automatic publish; a service forgetting a deleted employee,
        # migration 0206) have no admin, and only they.
        sa.CheckConstraint(
            "(admin_user_id IS NULL) = ((action_type = 'service_published' "
            "AND COALESCE(confirmed_payload->>'automatic', '') = 'true') "
            "OR action_type = 'service_user_data_forgotten')",
            name="ck_audit_admin_actions_system_row",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    timestamp = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    # NULL only on a system row (``confirmed_payload.automatic``): migration 0176.
    admin_user_id = sa.Column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True)
    action_type = sa.Column(sa.Text, nullable=False)
    prompt = sa.Column(sa.Text, nullable=True)
    draft_payload = sa.Column(JSONB, nullable=True)
    confirmed_payload = sa.Column(JSONB, nullable=True)
    agent_actions = sa.Column(ARRAY(JSONB), nullable=True)
    tables_written = sa.Column(ARRAY(sa.Text), nullable=True)
    agent_trace_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("audit_trace_events.id"), nullable=True
    )
    status = sa.Column(sa.Text, nullable=False)


class AuditOauthEvent(Base):
    """Immutable OAuth consent / token lifecycle record. Append-only — no UPDATE or DELETE.

    ``mcp_server_id`` is nullable with ``ON DELETE SET NULL`` (migration
    0096) — a server with consent history must stay deletable,
    and this append-only table must never be pruned to allow it.
    ``mcp_server_name`` denormalises the server's name at write time (never
    updated), mirroring ``audit_tool_calls.mcp_server``/``skill_name`` next
    to their own FKs, so a row stays readable after its server is gone.
    """

    __tablename__ = "audit_oauth_events"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("event_type", OauthEventType), name="audit_oauth_events_event_type_check"
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    timestamp = sa.Column(
        sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW, index=True
    )
    user_id = sa.Column(UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False, index=True)
    mcp_server_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("mcp_servers.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    mcp_server_name = sa.Column(sa.Text, nullable=False)
    event_type = sa.Column(sa.Text, nullable=False, index=True)
    payload = sa.Column(JSONB, nullable=True)


class AdminActionResolution(Base):
    """Terminal outcome for an audit_admin_actions draft. Append-only — no UPDATE or DELETE.

    UNIQUE on action_id enforces at-most-one resolution per draft at the DB level.
    """

    __tablename__ = "audit_admin_action_resolutions"
    __table_args__ = (
        sa.CheckConstraint(
            sql_in("resolution", AdminResolutionStatus),
            name="ck_audit_admin_action_resolutions_resolution",
        ),
        sa.UniqueConstraint("action_id", name="uq_audit_admin_action_resolutions_action_id"),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    action_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("audit_admin_actions.id"), nullable=False
    )
    resolution = sa.Column(sa.Text, nullable=False)
    confirmed_payload = sa.Column(JSONB, nullable=True)
    tables_written = sa.Column(ARRAY(sa.Text), nullable=True)
    resolved_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
