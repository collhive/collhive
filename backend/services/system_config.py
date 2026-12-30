"""Service layer for the admin System Config domain.

Moved verbatim (behavior-preserving) out of ``backend/api/admin/system.py``
— mirrors ``backend/services/llm_models.py``'s convention: service functions
are HTTP-agnostic (never import or raise ``fastapi.HTTPException``, only
``backend.services.errors.ServiceError`` subclasses) so they can be called
directly by either a REST handler (``backend/api/admin/system.py``) or an
Admin Control MCP tool (``backend/admin_agent/tools/system_config.py`` /
``system_config_write.py``). Each caller translates a raised
``ServiceError`` into its own transport's error shape.

``system_config`` is a singleton row (``CHECK (id = 1)``) — there is no id
parameter anywhere in this module, unlike the collection-shaped domains
(``llm_models``/``skills``/``rbac``). The pre-refactor 404 ("System not
configured") is preserved exactly as ``NotFoundError`` on both read and
write. The ``write_admin_action`` call preserves the exact
``AdminActionType.CONFIG_FIX_APPLIED`` + payload shape (``exclude_none``,
NOT ``exclude_unset`` — this one predates the convention and is kept
byte-identical to the pre-refactor handler) the pre-refactor REST handler
used.

The four model settings are ordered lists in ``system_model_entries`` (migration
0166), owned by ``backend.services.model_settings``; the
Admin Assistant's three model callers resolve ``admin_agent`` through
``backend.agents.backups.resolve_system_models`` (the caller's own
``resolve_model`` is passed in, so tests patching it where each caller
imports it keep working).
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import (
    CHAT_MAX_PERSONAS_PER_TURN_MAX,
    CHAT_MAX_PERSONAS_PER_TURN_MIN,
    CHAT_USER_RUNNING_TURNS_LIMIT_MAX,
    CHAT_USER_RUNNING_TURNS_LIMIT_MIN,
    ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX,
    ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN,
    HISTORY_MAX_TOKENS_MAX,
    HISTORY_MAX_TOKENS_MIN,
    SUMMARY_MAX_TOKENS_MAX,
    SUMMARY_MAX_TOKENS_MIN,
)
from backend.db.constants import AdminActionStatus, AdminActionType, SystemModelSetting
from backend.db.models.platform import SystemConfig
from backend.schemas.system_config import SystemConfigPatch, SystemConfigResponse
from backend.services import model_settings
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action


async def _get_config_or_404(db: AsyncSession) -> SystemConfig:
    result = await db.execute(select(SystemConfig).limit(1))
    config = result.scalar_one_or_none()
    if config is None:
        raise NotFoundError("System not configured")
    return config


async def get_system_config() -> SystemConfigResponse:
    """Return the singleton system_config row.

    Raises ``NotFoundError`` (HTTP 404) if the row doesn't exist (seed never
    ran).
    """
    async with session() as db:
        config = await _get_config_or_404(db)
        return await _response(db, config)


def validate_environment_max_sandboxes_total(value: object) -> int:
    """The global sandbox ceiling: an integer from
    ``ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN`` to ``_MAX``, else
    ``ValidationError`` (422) — the one check behind the REST route and the
    Admin Assistant's ``update_system_config`` (both reach
    ``update_system_config`` below)."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN <= value <= ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX
    ):
        raise ValidationError(
            "environment_max_sandboxes_total must be a whole number from "
            f"{ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN} to {ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX}."
        )
    return value


def validate_chat_user_running_turns_limit(value: object) -> int:
    """The per-user limit of running chat turns: an
    integer from ``CHAT_USER_RUNNING_TURNS_LIMIT_MIN`` to ``_MAX``, else
    ``ValidationError`` (422) - shared by the REST route and the Admin
    Assistant's ``update_system_config``."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not CHAT_USER_RUNNING_TURNS_LIMIT_MIN <= value <= CHAT_USER_RUNNING_TURNS_LIMIT_MAX
    ):
        raise ValidationError(
            "chat_user_running_turns_limit must be a whole number from "
            f"{CHAT_USER_RUNNING_TURNS_LIMIT_MIN} to {CHAT_USER_RUNNING_TURNS_LIMIT_MAX}."
        )
    return value


def validate_chat_max_personas_per_turn(value: object) -> int:
    """The most personas that may answer one chat turn: an integer from
    ``CHAT_MAX_PERSONAS_PER_TURN_MIN`` to ``_MAX``, else ``ValidationError`` (422) -
    shared by the REST route and the Admin Assistant's ``update_system_config``."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not CHAT_MAX_PERSONAS_PER_TURN_MIN <= value <= CHAT_MAX_PERSONAS_PER_TURN_MAX
    ):
        raise ValidationError(
            "chat_max_personas_per_turn must be a whole number from "
            f"{CHAT_MAX_PERSONAS_PER_TURN_MIN} to {CHAT_MAX_PERSONAS_PER_TURN_MAX}."
        )
    return value


def validate_history_max_tokens(value: object) -> int:
    """The conversation-history cost cap: a positive whole number,
    else ``ValidationError`` (422) - shared by the REST route and the Admin
    Assistant's ``update_system_config``."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not HISTORY_MAX_TOKENS_MIN <= value <= HISTORY_MAX_TOKENS_MAX
    ):
        raise ValidationError("history_max_tokens must be a whole number greater than 0.")
    return value


def validate_summary_max_tokens(value: object) -> int:
    """The rolling summary's size cap: a positive whole number, else
    ``ValidationError`` (422) - shared by the REST route and the Admin
    Assistant's ``update_system_config``."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not SUMMARY_MAX_TOKENS_MIN <= value <= SUMMARY_MAX_TOKENS_MAX
    ):
        raise ValidationError("summary_max_tokens must be a whole number greater than 0.")
    return value


async def _response(db: AsyncSession, config: SystemConfig) -> SystemConfigResponse:
    """The row plus each model setting's list — one
    statement for all four lists."""
    lists = await model_settings.load_lists_many(db, "system", list(SystemModelSetting))
    fields = {
        name: getattr(config, name)
        for name in SystemConfigResponse.model_fields
        if not name.endswith("_models")
    }
    for setting in SystemModelSetting:
        fields[model_settings.system_models_field(setting)] = lists[setting]
    return SystemConfigResponse.model_validate(fields)


async def update_system_config(actor: Actor, patch: SystemConfigPatch) -> SystemConfigResponse:
    """Partially update the singleton system_config row, write its audit row,
    and return it.

    Only fields present on ``patch`` are applied (``exclude_unset``).
    Raises ``NotFoundError`` (HTTP 404) if the row doesn't exist. Raises
    ``ValidationError``: 422 for an ``environment_max_sandboxes_total``
    outside its bounds (``validate_environment_max_sandboxes_total``;
    ``null`` leaves it unchanged).

    Each model setting a patch touches (``<setting>_models``) is validated
    as a whole by ``backend.services.model_settings`` (``ValidationError``,
    422: an unknown model or chain, a repeated entry) and its list replaced,
    in the same transaction as the row.
    """
    async with session() as db:
        config = await _get_config_or_404(db)

        data = patch.model_dump(exclude_unset=True)
        patch_lists = {
            model_settings.system_models_field(setting): getattr(
                patch, model_settings.system_models_field(setting)
            )
            for setting in SystemModelSetting
        }

        # The global sandbox ceiling — null leaves it as is.
        if "environment_max_sandboxes_total" in data:
            if data["environment_max_sandboxes_total"] is None:
                del data["environment_max_sandboxes_total"]
            else:
                validate_environment_max_sandboxes_total(data["environment_max_sandboxes_total"])

        # The per-user running-turns limit - null leaves it as is.
        if "chat_user_running_turns_limit" in data:
            if data["chat_user_running_turns_limit"] is None:
                del data["chat_user_running_turns_limit"]
            else:
                validate_chat_user_running_turns_limit(data["chat_user_running_turns_limit"])

        # The most personas per chat turn - null leaves it as is.
        if "chat_max_personas_per_turn" in data:
            if data["chat_max_personas_per_turn"] is None:
                del data["chat_max_personas_per_turn"]
            else:
                validate_chat_max_personas_per_turn(data["chat_max_personas_per_turn"])

        # The workspace default of "Ask before a tool runs" - null
        # leaves it as is (the schema already restricts it to the three values).
        if "ask_before_tool" in data and data["ask_before_tool"] is None:
            del data["ask_before_tool"]

        # The automation write switch - null leaves it as is.
        if "automations_allow_writes" in data and data["automations_allow_writes"] is None:
            del data["automations_allow_writes"]

        # The notifications switch - null leaves it as is.
        if "push_notifications_enabled" in data and data["push_notifications_enabled"] is None:
            del data["push_notifications_enabled"]

        # The history cost cap - null leaves it as is.
        if "history_max_tokens" in data:
            if data["history_max_tokens"] is None:
                del data["history_max_tokens"]
            else:
                validate_history_max_tokens(data["history_max_tokens"])

        # The summary's size cap and its switch - null leaves them.
        if "summary_max_tokens" in data:
            if data["summary_max_tokens"] is None:
                del data["summary_max_tokens"]
            else:
                validate_summary_max_tokens(data["summary_max_tokens"])
        if "summarise_older_messages" in data and data["summarise_older_messages"] is None:
            del data["summarise_older_messages"]

        # Every setting the patch touches, validated
        # whole by the shared service (each ``<setting>_models`` key leaves
        # ``data`` — it is not a column). Settings are written in
        # ``SystemModelSetting`` order (the list-lock order).
        touched: dict[SystemModelSetting, model_settings.ValidatedList] = {}
        for setting in SystemModelSetting:
            field = model_settings.system_models_field(setting)
            if field not in data:
                continue
            touched[setting] = await model_settings.validate(
                db, patch_lists[field] or [], field=field
            )
            del data[field]
        for setting, validated in touched.items():
            await model_settings.persist(db, model_settings.SettingOwner.system(setting), validated)

        for field, value in data.items():
            setattr(config, field, value)
        config.updated_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(config)
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                **patch.model_dump(exclude_none=True, mode="json"),
                # Each touched setting's resulting list — so a clear (an
                # explicit null) is recorded as ``[]`` rather than dropped by
                # ``exclude_none``.
                **{
                    model_settings.system_models_field(setting): [
                        e.model_dump(mode="json") for e in validated.entries
                    ]
                    for setting, validated in touched.items()
                },
            },
            tables_written=["system_config", "system_model_entries"]
            if touched
            else ["system_config"],
        )
        return await _response(db, config)
