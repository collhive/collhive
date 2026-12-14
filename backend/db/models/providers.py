import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from backend.constants import (
    DEFAULT_HONOR_RETRY_AFTER,
    DEFAULT_LLM_MAX_RETRIES,
    DEFAULT_LLM_OUTPUT_RETRIES,
    DEFAULT_RETRY_AFTER_MAX_SECONDS,
    DEFAULT_RETRY_FIXED_WAIT_SECONDS,
    LLM_MAX_RETRIES_MAX,
    LLM_MAX_RETRIES_MIN,
    LLM_OUTPUT_RETRIES_MAX,
    LLM_OUTPUT_RETRIES_MIN,
    MAX_OUTPUT_TOKENS_MAX,
    MAX_OUTPUT_TOKENS_MIN,
    RETRY_AFTER_MAX_SECONDS_MAX,
    RETRY_AFTER_MAX_SECONDS_MIN,
    RETRY_FIXED_WAIT_SECONDS_MAX,
    RETRY_FIXED_WAIT_SECONDS_MIN,
    TOOL_RESULT_CHARS_MAX,
    TOOL_RESULT_CHARS_MIN,
)
from backend.db.base import Base
from backend.db.constants import NOW, ProviderKind, RetryWaitStrategy, ThinkingLevel, sql_in


class LlmProvider(Base):
    __tablename__ = "llm_providers"

    __table_args__ = (
        # Migration 0113.
        sa.CheckConstraint(sql_in("kind", ProviderKind), name="ck_llm_providers_kind"),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = sa.Column(sa.Text, unique=True, nullable=False)
    # Which pydantic-ai provider class the models are built with;
    # the name is a free label.
    kind = sa.Column(sa.Text, nullable=False)
    base_url = sa.Column(sa.Text, nullable=False)
    org_id = sa.Column(sa.Text, nullable=True)
    default_params = sa.Column(JSONB, nullable=True)
    model_discovery_url = sa.Column(sa.Text, nullable=True)
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default="true")
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class LlmModel(Base):
    __tablename__ = "llm_models"

    __table_args__ = (
        sa.CheckConstraint(
            sql_in("thinking_level", ThinkingLevel),
            name="ck_llm_models_thinking_level",
        ),
        sa.CheckConstraint(
            "modalities <@ '{image,document,audio,video}'::text[]",
            name="ck_llm_models_modalities",
        ),
        # Migration 0131 — the model's retry policy bounds.
        sa.CheckConstraint(
            f"max_retries BETWEEN {LLM_MAX_RETRIES_MIN} AND {LLM_MAX_RETRIES_MAX}",
            name="ck_llm_models_max_retries",
        ),
        sa.CheckConstraint(
            "retry_after_max_seconds BETWEEN "
            f"{RETRY_AFTER_MAX_SECONDS_MIN} AND {RETRY_AFTER_MAX_SECONDS_MAX}",
            name="ck_llm_models_retry_after_max_seconds",
        ),
        sa.CheckConstraint(
            sql_in("retry_wait_strategy", RetryWaitStrategy),
            name="ck_llm_models_retry_wait_strategy",
        ),
        sa.CheckConstraint(
            "retry_fixed_wait_seconds BETWEEN "
            f"{RETRY_FIXED_WAIT_SECONDS_MIN} AND {RETRY_FIXED_WAIT_SECONDS_MAX}",
            name="ck_llm_models_retry_fixed_wait_seconds",
        ),
        # Migration 0161 — pydantic-ai's output-retry ceiling.
        sa.CheckConstraint(
            f"output_retries BETWEEN {LLM_OUTPUT_RETRIES_MIN} AND {LLM_OUTPUT_RETRIES_MAX}",
            name="ck_llm_models_output_retries",
        ),
        # Migration 0148 — NULL (the provider's default) or in bounds.
        sa.CheckConstraint(
            "max_output_tokens IS NULL OR max_output_tokens BETWEEN "
            f"{MAX_OUTPUT_TOKENS_MIN} AND {MAX_OUTPUT_TOKENS_MAX}",
            name="ck_llm_models_max_output_tokens",
        ),
        # Migration 0150 — NULL (automatic) or in bounds.
        sa.CheckConstraint(
            "max_tool_result_chars IS NULL OR max_tool_result_chars BETWEEN "
            f"{TOOL_RESULT_CHARS_MIN} AND {TOOL_RESULT_CHARS_MAX}",
            name="ck_llm_models_max_tool_result_chars",
        ),
        sa.CheckConstraint(
            "thinking_budget_tokens IS NULL OR thinking_budget_tokens > 0",
            name="ck_llm_models_thinking_budget_tokens",
        ),
    )

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    provider_id = sa.Column(UUID(as_uuid=True), sa.ForeignKey("llm_providers.id"), nullable=False)
    model_identifier = sa.Column(sa.Text, nullable=False)
    display_name = sa.Column(sa.Text, nullable=False)
    context_window = sa.Column(sa.Integer, nullable=True)
    cost_per_1k_input_tokens = sa.Column(sa.Numeric, nullable=True)
    cost_per_1k_output_tokens = sa.Column(sa.Numeric, nullable=True)
    thinking_level = sa.Column(sa.Text, nullable=True)
    modalities = sa.Column(
        sa.ARRAY(sa.Text),
        nullable=False,
        default=list,
        server_default=sa.text("'{}'::text[]"),
    )
    enabled = sa.Column(sa.Boolean, nullable=False, default=True, server_default="true")
    # The retry policy for a temporary failure (429, 5xx,
    # overloaded, dropped connection). Bounds and defaults: backend/constants.py.
    max_retries = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_LLM_MAX_RETRIES,
        server_default=str(DEFAULT_LLM_MAX_RETRIES),
    )
    honor_retry_after = sa.Column(
        sa.Boolean,
        nullable=False,
        default=DEFAULT_HONOR_RETRY_AFTER,
        server_default="true" if DEFAULT_HONOR_RETRY_AFTER else "false",
    )
    retry_after_max_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_RETRY_AFTER_MAX_SECONDS,
        server_default=str(DEFAULT_RETRY_AFTER_MAX_SECONDS),
    )
    retry_wait_strategy = sa.Column(
        sa.Text,
        nullable=False,
        default=RetryWaitStrategy.EXPONENTIAL_JITTER.value,
        server_default=RetryWaitStrategy.EXPONENTIAL_JITTER.value,
    )
    retry_fixed_wait_seconds = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_RETRY_FIXED_WAIT_SECONDS,
        server_default=str(DEFAULT_RETRY_FIXED_WAIT_SECONDS),
    )
    # The sixth retry setting (see backend/constants.py).
    output_retries = sa.Column(
        sa.Integer,
        nullable=False,
        default=DEFAULT_LLM_OUTPUT_RETRIES,
        server_default=str(DEFAULT_LLM_OUTPUT_RETRIES),
    )
    # Optional cap on one reply's output tokens, sent as
    # `max_tokens` on every call to this model. NULL = send none (the
    # provider's default).
    max_output_tokens = sa.Column(sa.Integer, nullable=True)
    # Optional cap, in characters, on one tool result sent to
    # this model; NULL = automatic (a share of the context window).
    max_tool_result_chars = sa.Column(sa.Integer, nullable=True)
    # Optional thinking budget in tokens, sent in the provider's
    # own form (Gemini, OpenRouter, non-adaptive Anthropic) INSTEAD of the
    # thinking level; NULL = the level only.
    thinking_budget_tokens = sa.Column(sa.Integer, nullable=True)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)


class ModelChain(Base):
    """A named, ordered list of models (migration 0123).

    Defined on Admin → Providers → Chains. A chain holds MODELS only, never
    other chains. An entry of any model setting's backup
    list may name a chain, which expands to its members in order.

    The name is unique ignoring case and surrounding whitespace (the
    ``personas.name`` / ``security_profiles.name`` shape).
    """

    __tablename__ = "model_chains"

    id = sa.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)
    updated_at = sa.Column(sa.TIMESTAMP(timezone=True), nullable=False, server_default=NOW)

    __table_args__ = (
        sa.Index(
            "ix_model_chains_name_lower_unique",
            sa.text("lower(btrim(name))"),
            unique=True,
        ),
    )


class ModelChainMember(Base):
    """One model in a chain, at a 0-based position.

    Both FKs CASCADE: deleting a chain drops its members, and deleting a
    model (directly, or with its provider) removes it from every chain —
    by design. The model-delete and provider-delete services
    record which chains lost a member in their audit rows, and the admin
    confirm names them beforehand.
    """

    __tablename__ = "model_chain_members"

    chain_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("model_chains.id", ondelete="CASCADE"),
        primary_key=True,
    )
    model_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("llm_models.id", ondelete="CASCADE"),
        primary_key=True,
    )
    position = sa.Column(sa.Integer, nullable=False)

    __table_args__ = (
        sa.UniqueConstraint("chain_id", "position", name="uq_model_chain_members_chain_position"),
        sa.CheckConstraint("position >= 0", name="ck_model_chain_members_position"),
        sa.Index("ix_model_chain_members_model_id", "model_id"),
    )
