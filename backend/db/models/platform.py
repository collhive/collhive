import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from backend.constants import (
    CHAT_MAX_PERSONAS_PER_TURN_MAX,
    CHAT_MAX_PERSONAS_PER_TURN_MIN,
    CHAT_USER_RUNNING_TURNS_LIMIT_MAX,
    CHAT_USER_RUNNING_TURNS_LIMIT_MIN,
    DEFAULT_CHAT_MAX_PERSONAS_PER_TURN,
    DEFAULT_CHAT_USER_RUNNING_TURNS_LIMIT,
    DEFAULT_ENVIRONMENT_MAX_SANDBOXES_TOTAL,
    DEFAULT_HISTORY_MAX_TOKENS,
    DEFAULT_SUMMARY_MAX_TOKENS,
    ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX,
    ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN,
)
from backend.db.base import Base
from backend.db.constants import NOW, AskBeforeTool, ToolErrorPolicy, UpdateChannel, sql_in


class SystemConfig(Base):
    """Installation-level state. Singleton — exactly one row, enforced by CHECK (id = 1)."""

    __tablename__ = "system_config"
    __table_args__ = (
        sa.CheckConstraint("id = 1", name="ck_system_config_singleton"),
        sa.CheckConstraint(
            sql_in("update_channel", UpdateChannel), name="ck_system_config_update_channel"
        ),
        sa.CheckConstraint(
            sql_in("tool_error_policy", ToolErrorPolicy),
            name="ck_system_config_tool_error_policy",
        ),
        sa.CheckConstraint(
            sql_in("ask_before_tool", AskBeforeTool),
            name="ck_system_config_ask_before_tool",
        ),
        sa.CheckConstraint(
            f"environment_max_sandboxes_total BETWEEN {ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN} "
            f"AND {ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX}",
            name="ck_system_config_environment_max_sandboxes_total",
        ),
        sa.CheckConstraint(
            f"chat_user_running_turns_limit BETWEEN {CHAT_USER_RUNNING_TURNS_LIMIT_MIN} "
            f"AND {CHAT_USER_RUNNING_TURNS_LIMIT_MAX}",
            name="ck_system_config_chat_user_running_turns_limit",
        ),
        sa.CheckConstraint(
            f"chat_max_personas_per_turn BETWEEN {CHAT_MAX_PERSONAS_PER_TURN_MIN} "
            f"AND {CHAT_MAX_PERSONAS_PER_TURN_MAX}",
            name="ck_system_config_chat_max_personas_per_turn",
        ),
        sa.CheckConstraint("history_max_tokens > 0", name="ck_system_config_history_max_tokens"),
        sa.CheckConstraint("summary_max_tokens > 0", name="ck_system_config_summary_max_tokens"),
    )

    id = sa.Column(sa.SmallInteger, primary_key=True, default=1)
    platform_version = sa.Column(sa.Text, nullable=False)
    update_channel = sa.Column(
        sa.Text,
        nullable=False,
        default=UpdateChannel.STABLE,
        server_default=sa.text(f"'{UpdateChannel.STABLE}'"),
    )
    offline_mode = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # The four model settings (Supervisor, Admin Assistant, title generator,
    # guard) are ordered model lists in ``system_model_entries`` keyed by
    # the setting name (migration 0166 — the former
    # ``<setting>_model_id`` columns are entry 1 of each).
    chat_policy_enabled = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    chat_policy_whitelist = sa.Column(sa.Text, nullable=True)
    chat_policy_blacklist = sa.Column(sa.Text, nullable=True)
    chat_policy_refusal_message = sa.Column(sa.Text, nullable=True)
    tool_error_policy = sa.Column(
        sa.Text,
        nullable=False,
        default=ToolErrorPolicy.RETRY_READ_ONLY,
        server_default=sa.text(f"'{ToolErrorPolicy.RETRY_READ_ONLY}'"),
    )
    # Decision 2026-10-14: the most execution-environment
    # sessions live at once across every environment (each environment's
    # own `max_instances` applies too).
    environment_max_sandboxes_total = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_ENVIRONMENT_MAX_SANDBOXES_TOTAL,
        server_default=sa.text(str(DEFAULT_ENVIRONMENT_MAX_SANDBOXES_TOTAL)),
    )
    # The Default sandbox runner has been seeded from SANDBOX_RUNNER_URL (or a first
    # runner was created through the API). The env vars seed only while this is false AND the
    # table is empty, so deleting the last runner is a deliberate empty that is never re-seeded.
    sandbox_runner_seeded = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    # The most chat turns one user may have running
    # at once across their conversations; a turn over it waits queued. Paused
    # turns do not count.
    chat_user_running_turns_limit = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_CHAT_USER_RUNNING_TURNS_LIMIT,
        server_default=sa.text(str(DEFAULT_CHAT_USER_RUNNING_TURNS_LIMIT)),
    )
    # Migration 0214: the most personas that may answer one chat turn, each in its own
    # bubble; 1 = chaining off.
    chat_max_personas_per_turn = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_CHAT_MAX_PERSONAS_PER_TURN,
        server_default=sa.text(str(DEFAULT_CHAT_MAX_PERSONAS_PER_TURN)),
    )
    # The cost cap on the conversation history a chat turn sends -
    # in estimated tokens, the most ANY model call may carry. Each call then
    # fits what its own model's context window leaves room for.
    history_max_tokens = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_HISTORY_MAX_TOKENS,
        server_default=sa.text(str(DEFAULT_HISTORY_MAX_TOKENS)),
    )
    # Migration 0177: which tools on "Default" ask the employee
    # before they run in chat - write_tools (anything not read-only,
    # unclassified included) | destructive_only | never.
    ask_before_tool = sa.Column(
        sa.Text,
        nullable=False,
        default=AskBeforeTool.WRITE_TOOLS,
        server_default=sa.text(f"'{AskBeforeTool.WRITE_TOOLS}'"),
    )
    # Migration 0198: "Allow automations to write" - on by default. Off makes
    # every automation read-only again; the owners' approvals are kept but inert.
    automations_allow_writes = sa.Column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    # Migration 0224: "Phone and desktop notifications" - on by default. Off: nothing is sent,
    # the chat hides the Notifications item, and subscriptions stay but are unused.
    push_notifications_enabled = sa.Column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    # When the one-time upgrade backfill of write-tool approvals for personal-skill
    # steps ran (NULL = not yet; ``automation_approval_backfill``).
    automation_approvals_backfilled_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=True)
    # The rolling conversation summary - on by default; it costs
    # nothing unless a call would otherwise leave messages out. The cap is the
    # most tokens the summary may take (the summariser's answer cap, and the
    # room the summary takes in the history fit). The summariser is the
    # ``summary`` model list in ``system_model_entries``.
    summarise_older_messages = sa.Column(
        sa.Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    summary_max_tokens = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_SUMMARY_MAX_TOKENS,
        server_default=sa.text(str(DEFAULT_SUMMARY_MAX_TOKENS)),
    )
    # This installation's id, generated once.
    # Every sandbox's `collhive.session_id` label starts with it, so the
    # session reconcile deletes only this install's orphans on a shared
    # Docker daemon.
    install_id = sa.Column(
        UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")
    )
    last_migration = sa.Column(sa.Text, nullable=True)
    maintenance_mode = sa.Column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    maintenance_message = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class BusPayload(Base):
    """A live frame too large for one bus notification (migration 0157): ciphertext only, deleted
    after ``BUS_PAYLOAD_TTL_SECONDS``. The notification carries the id; see
    ``backend.services.bus_payloads``."""

    __tablename__ = "bus_payloads"
    __table_args__ = (sa.Index("ix_bus_payloads_created_at", "created_at"),)

    id = sa.Column(UUID(as_uuid=True), primary_key=True)
    payload = sa.Column(sa.LargeBinary, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class ChatRunnerRow(Base):
    """A live chat runner (migration 0158): its id, a
    host/process label, when it started, a heartbeat every few seconds, the
    slots it has in use and its cap. Transient presence, never a record: a
    runner deletes its row on a clean stop, housekeeping deletes stale ones.
    See ``backend.services.chat_runners``."""

    __tablename__ = "chat_runners"
    __table_args__ = (sa.Index("ix_chat_runners_heartbeat_at", "heartbeat_at"),)

    id = sa.Column(UUID(as_uuid=True), primary_key=True)
    label = sa.Column(sa.Text, nullable=False)
    started_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    heartbeat_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    slots_in_use = sa.Column(sa.Integer, nullable=False, server_default=sa.text("0"))
    cap = sa.Column(sa.Integer, nullable=False)


class ProcessActivityRow(Base):
    """One row per running CollHive process (migration
    0160): its role, host/pid label, the ``application_name`` its database
    connections carry, and a small JSON snapshot of its pool, the holder of
    each connection and the model and tool calls in flight. Overwritten in
    place every few seconds (live only, never appended), deleted
    by the process on a clean stop and by housekeeping when stale. The snapshot
    holds ids, names, counts and timestamps only - never content. Not an audit table. See
    ``backend.activity`` and ``backend.services.process_activity``."""

    __tablename__ = "process_activity"
    __table_args__ = (sa.Index("ix_process_activity_updated_at", "updated_at"),)

    id = sa.Column(UUID(as_uuid=True), primary_key=True)
    role = sa.Column(sa.Text, nullable=False)
    label = sa.Column(sa.Text, nullable=False)
    application_name = sa.Column(sa.Text, nullable=False)
    started_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    snapshot = sa.Column(JSONB, nullable=False)
