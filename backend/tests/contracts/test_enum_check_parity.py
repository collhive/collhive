"""Contract test: closed-set StrEnums vs their DB CHECK constraints.

`TraceEventType`/`AuditStatus`/`AdminActionType`/`AdminActionStatus`
(`backend/db/constants.py`) are extended by hand in lockstep with the
matching CHECK constraint in `backend/db/models/governance.py` across many
migrations (0036, 0052, 0088, 0091, ...), with nothing asserting the two
sets actually stay equal — a missing value has only ever surfaced when a
live INSERT hits the CHECK at runtime.

This reads each CHECK constraint's *actual, live* definition off a freshly
migrated database via `pg_get_constraintdef` and compares its allowed-value
set, in both directions, against the corresponding enum — mirroring how the
migration contract tests (`test_migrations_part1.py` onward) assert DB structure directly
rather than trusting the ORM/schema layer to agree with it.

Found while auditing this gap:
the same gap exists for `audit_tool_calls.status` ↔
`AuditStatus` and `audit_admin_actions.action_type` ↔ `AdminActionType` —
both covered here, alongside a fourth pair this sweep also found unguarded,
`audit_admin_actions.status` ↔ `AdminActionStatus`.

The first version of this file only covered
those 4 pairs via a hand-picked parametrize list, out of the ~23+ CHECK
constraints in the schema that are actually enum-shaped — nothing stopped
that list from silently going stale the same way the CHECKs it exists to
guard against did. `_ENUM_CHECK_MAP` below now covers every one of them
(27 pairs 's migration 0094 — see the map's own comment
on `ck_automation_instances_status` for why `ck_automations_status` isn't a
28th), and `test_every_metadata_enum_shaped_check_is_mapped_or_exempted`
derives its own completeness check from `Base.metadata` — the ORM's own
live view of every declared CHECK constraint — rather than trusting a
second hand-maintained list to stay in sync with the first: a newly added
enum-shaped CHECK with no entry in `_ENUM_CHECK_MAP` (or a documented
exemption in `_NOT_ENUM_BACKED`) fails that test immediately, by name.
"""

import os
import re

import pytest
import sqlalchemy

import backend.db.models  # noqa: F401 -- registers most ORM models' CheckConstraints on Base.metadata
import backend.db.models.admin_chat  # noqa: F401 -- not imported by db.models.__init__, see below
import backend.db.models.api_wrappers  # noqa: F401 -- not imported by db.models.__init__, see below
import backend.db.models.oauth_consent  # noqa: F401 -- not imported by db.models.__init__, see below
from backend.constants import EnvironmentGpu
from backend.db.base import Base
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    AdminChatFileDirection,
    AdminResolutionStatus,
    AiStepSource,
    AnswerCheckStatus,
    AskBeforeTool,
    AttachmentOrigin,
    AuditErrorPhase,
    AuditStatus,
    AuditStepStatus,
    AuthSource,
    AutomationBlockKind,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
    BuiltinTool,
    CopiedAnswerStatus,
    CutOffReason,
    DefinitionImportAction,
    DefinitionKind,
    DetailedViewMode,
    DetailLevel,
    EnvironmentBuildStatus,
    EnvironmentSessionEndReason,
    EnvironmentSessionStatus,
    EnvironmentTestStatus,
    MaxAutonomy,
    McpAuthType,
    McpCredentialScheme,
    McpCredentialScope,
    McpOauthClientAuthMethod,
    McpOauthDiscoveredField,
    McpServerKind,
    Modality,
    OauthEventType,
    PathWhen,
    ProfileEffect,
    ProviderKind,
    RetryWaitStrategy,
    ServiceContainerEndReason,
    ServiceContainerStatus,
    ServiceLifecycle,
    ServiceNetworkAccess,
    ServiceRevisionStatus,
    ServiceRuntime,
    SessionTransport,
    StepRole,
    StorageBackend,
    SystemModelSetting,
    TenantAuthSources,
    ThinkingLevel,
    ToolAskMode,
    ToolErrorPolicy,
    TraceEventType,
    TurnStatus,
    TurnWaitReason,
    UpdateChannel,
    UserRole,
    WebhookAuthType,
    WrapperTransport,
)
from backend.tests.fixtures import migration_templates, parallel_db

# Every CHECK under test here is either built by `sql_in()`
# (backend/db/constants.py) as a plain `column IN ('a', 'b', ...)`, or an
# `<@` array-subset check (`ck_llm_models_modalities`); Postgres
# canonicalizes and renders these back via `pg_get_constraintdef` as
# `column = ANY (ARRAY['a'::text, 'b'::text, ...])` (or, for a nullable
# single-member set, plain `column = 'a'::text` — `ANY` over a one-element
# array simplifies away), and `column <@ '{a,b,c}'::text[]` respectively.
# This matches each quoted, `::text`-cast literal in either shape — for the
# array-subset shape the WHOLE `{a,b,c}` braced literal is captured as one
# token (`::text[]`'s cast still ends in the literal substring `::text`),
# unpacked separately below.
_CHECK_VALUE_RE = re.compile(r"'((?:[^'\\]|\\.)*)'::text")
_ARRAY_LITERAL_RE = re.compile(r"^\{(.*)\}$")


@pytest.fixture(scope="module")
def db_engine():
    """One database at head for this module (a copy of the head template): every test here
    only reads."""
    sync_url, async_url = parallel_db.base_urls(os.environ)
    with migration_templates.migrated_database(sync_url, async_url, "head") as db:
        engine = sqlalchemy.create_engine(db.sync_url)
        yield engine
        engine.dispose()


def _live_check_values(db_engine, constraint_name: str) -> set[str]:
    """The allowed-value set a named CHECK constraint enforces, read from `pg_catalog`."""
    with db_engine.connect() as conn:
        row = conn.execute(
            sqlalchemy.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :name"
            ),
            {"name": constraint_name},
        ).first()
    assert row is not None, f"constraint {constraint_name!r} not found in the migrated database"
    values: set[str] = set()
    for token in _CHECK_VALUE_RE.findall(row[0]):
        array_match = _ARRAY_LITERAL_RE.match(token)
        if array_match:
            # The `<@` array-subset shape (`ck_llm_models_modalities`) —
            # the whole braced literal is captured as ONE quoted token by
            # `_CHECK_VALUE_RE`; unpack it into its member values.
            values.update(v for v in array_match.group(1).split(",") if v)
        else:
            values.add(token)
    assert values, f"parsed zero values out of constraint {constraint_name!r} def: {row[0]!r}"
    return values


# --- Which live CHECK constraint enforces which closed-set StrEnum -------
#
# Hand-maintained: the column name alone isn't enough to name the right
# enum (several columns share names like `status`/`role`/`trigger` across
# tables backed by different enums), and two entries here aren't produced
# by `sql_in()` at all — `mcp_servers_kind_check` is a migration-only
# constraint with no `sa.CheckConstraint` counterpart anywhere in
# `backend/db/models/`, and `ck_llm_models_modalities` uses a `<@`
# array-subset shape rather than `IN`.
#
# `test_every_metadata_enum_shaped_check_is_mapped_or_exempted` below is
# the completeness half: it walks every `CheckConstraint` SQLAlchemy
# actually knows about (`Base.metadata`) that LOOKS enum-shaped (a plain
# `col IN (...)`, a nullable `col IS NULL OR col IN (...)`, or a
# `col <@ '{...}'::text[]` array-subset form) and fails if its name isn't a
# key here — or in `_NOT_ENUM_BACKED`, for the few CHECKs of this shape
# with no matching StrEnum at all — so a newly added enum-shaped CHECK
# can't silently ship unparametrized. `mcp_servers_kind_check` is listed
# here anyway even though that walk can never find it (see its own comment
# below): being untestable by the completeness sweep is not a reason to
# leave it untested by the parity check itself.
_ENUM_CHECK_MAP: dict[str, type] = {
    "ck_message_answer_checks_status": AnswerCheckStatus,
    "ck_audit_admin_action_resolutions_resolution": AdminResolutionStatus,
    "ck_audit_admin_actions_status": AdminActionStatus,
    "ck_audit_admin_actions_action_type": AdminActionType,
    # Migration 0132.
    "ck_environment_builds_status": EnvironmentBuildStatus,
    # Migration 0132.
    "ck_environment_tests_status": EnvironmentTestStatus,
    # Migration 0135.
    "ck_environment_sessions_status": EnvironmentSessionStatus,
    "ck_environment_sessions_ended_reason": EnvironmentSessionEndReason,
    # Migration 0188: the enum is in backend.constants (the runner reads it too).
    "ck_execution_environments_gpu": EnvironmentGpu,
    # Migration 0170.
    "ck_services_runtime": ServiceRuntime,
    # Migration 0182.
    "ck_services_lifecycle": ServiceLifecycle,
    "ck_services_network_access": ServiceNetworkAccess,
    "ck_service_revisions_runtime": ServiceRuntime,
    "ck_service_revisions_status": ServiceRevisionStatus,
    "ck_service_containers_status": ServiceContainerStatus,
    "ck_service_containers_ended_reason": ServiceContainerEndReason,
    "audit_oauth_events_event_type_check": OauthEventType,
    "ck_audit_tool_call_steps_status": AuditStepStatus,
    "ck_audit_tool_calls_automation_trigger": AutomationTrigger,
    "ck_audit_tool_calls_status": AuditStatus,
    # Migration 0199.
    "ck_audit_tool_calls_error_phase": AuditErrorPhase,
    "ck_audit_trace_events_event_type": TraceEventType,
    "ck_automation_blocks_source": AiStepSource,
    "ck_automation_blocks_kind": AutomationBlockKind,
    "ck_automation_blocks_max_autonomy": MaxAutonomy,
    "ck_automation_delivery_webhooks_auth_type": WebhookAuthType,
    # `automations.status`/`ck_automations_status` (the blueprint's own
    # now-superseded write-through column) was DROPPED by
    # migration 0094 — `AutomationInstance` is the sole surviving owner of
    # `AutomationStatus` on the wire, via this CHECK, so no second map
    # entry for the retired `automations` one exists (or should be
    # re-added: `Automation` no longer declares a `status` column at all —
    # see `backend/db/models/automations.py`'s own module docstring).
    "ck_automation_instances_status": AutomationStatus,
    "ck_automation_paths_when": PathWhen,
    "ck_automation_runs_status": AutomationRunStatus,
    "ck_automation_runs_trigger": AutomationTrigger,
    "ck_automation_steps_role": StepRole,
    "ck_automation_trigger_webhooks_auth_type": WebhookAuthType,
    "ck_llm_models_thinking_level": ThinkingLevel,
    "ck_llm_models_modalities": Modality,
    # Migration 0131.
    "ck_llm_models_retry_wait_strategy": RetryWaitStrategy,
    # Migration 0113.
    "ck_llm_providers_kind": ProviderKind,
    # Migration 0110.
    "ck_mcp_servers_auth_type": McpAuthType,
    "ck_mcp_servers_credential_scope": McpCredentialScope,
    "ck_mcp_servers_credential_scheme": McpCredentialScheme,
    "ck_mcp_servers_oauth_token_endpoint_auth_method": McpOauthClientAuthMethod,
    "ck_mcp_servers_oauth_discovered_fields": McpOauthDiscoveredField,
    # Migration 0105 (its skill list was dropped by 0109).
    "ck_security_profile_servers_effect": ProfileEffect,
    "ck_security_profile_tools_effect": ProfileEffect,
    "ck_message_attachments_storage_backend": StorageBackend,
    # Migration 0138.
    "ck_message_attachments_origin": AttachmentOrigin,
    # Migration 0183.
    "ck_admin_chat_files_direction": AdminChatFileDirection,
    # Migration 0151.
    "ck_messages_cut_off_reason": CutOffReason,
    # Migration 0212.
    "ck_messages_copied_answer_status": CopiedAnswerStatus,
    # Migration 0153.
    "ck_messages_turn_status": TurnStatus,
    # Migration 0155.
    "ck_messages_turn_wait_reason": TurnWaitReason,
    # Migration 0140.
    "ck_builtin_tool_settings_tool": BuiltinTool,
    "ck_users_role": UserRole,
    "ck_system_config_update_channel": UpdateChannel,
    "ck_system_config_tool_error_policy": ToolErrorPolicy,
    # Migration 0179.
    "ck_definition_imports_kind": DefinitionKind,
    # Migration 0180.
    "ck_definition_imports_action": DefinitionImportAction,
    # Migration 0177.
    "ck_system_config_ask_before_tool": AskBeforeTool,
    "ck_tool_ask_mode": ToolAskMode,
    # Migration 0124 (renamed, migration 0166).
    "ck_system_model_entries_setting": SystemModelSetting,
    "ck_tenant_config_detailed_view_mode": DetailedViewMode,
    "ck_tenant_config_auth_sources": TenantAuthSources,
    "ck_users_auth_source": AuthSource,
    # Migration 0213.
    "ck_users_detail_level": DetailLevel,
    "ck_groups_detail_level": DetailLevel,
    "ck_web_sessions_transport": SessionTransport,
    "api_wrappers_transport_check": WrapperTransport,
    # Not ORM-declared at all — `mcp_servers.kind`'s CHECK was created by a
    # raw `op.create_check_constraint` in migration 0015 (dropped and
    # recreated as-is by migration 0045) with no matching
    # `sa.CheckConstraint` in `McpServer.__table_args__`
    # (backend/db/models/configuration.py), so `Base.metadata` has no
    # `CheckConstraint` object for it and the completeness walk below can
    # never find it. Included here by hand so the parity check itself
    # still covers it.
    "mcp_servers_kind_check": McpServerKind,
}

# Enum-shaped CHECKs (by the same structural test the completeness walk
# uses) with no corresponding StrEnum in backend/db/constants.py — a closed
# set, just not one this module tracks. Exempted, not mapped, with the
# reason on record so a real gap can't hide behind "it's exempt".
_NOT_ENUM_BACKED: dict[str, str] = {
    "ck_messages_role": (
        "role is a plain 'user'/'assistant' literal pair with no "
        "corresponding StrEnum in backend/db/constants.py"
    ),
    "ck_admin_chat_messages_role": (
        "role is a plain 'user'/'assistant' literal pair with no "
        "corresponding StrEnum in backend/db/constants.py"
    ),
    "ck_test_status": (
        "status is a plain 'success'/'failed' literal pair (api_wrapper_"
        "operation_tests' own health-check log) with no corresponding "
        "StrEnum in backend/db/constants.py"
    ),
}

# Matches a plain `col IN (...)` or nullable `col IS NULL OR col IN (...)`
# CHECK — the shape `sql_in()` (backend/db/constants.py) produces, with or
# without the `f"{col} IS NULL OR {sql_in(...)}"` wrapper a few callers add
# for a nullable column. Anchored start-to-end so a multi-column/CASE/
# OR-of-ANDs CHECK (e.g. `ck_automation_blocks_kind_subtype`, a source/
# skill-id CASE pairing, a webhook auth-shape check) never matches — those
# aren't a single column's closed value set and don't belong in this parity
# check.
_ENUM_IN_SHAPE_RE = re.compile(r'^(?:"?\w+"? IS NULL OR )?"?\w+"? IN \([^()]*\)$')

# Matches the `<@` array-subset shape `ck_llm_models_modalities` uses.
_ENUM_ARRAY_SHAPE_RE = re.compile(r"^\w+ <@ '\{[^}]*\}'::text\[\]$")


def _metadata_enum_shaped_check_names() -> set[str]:
    """Every ORM-declared CHECK constraint whose SQL looks like a closed-set enum."""
    names: set[str] = set()
    for table in Base.metadata.tables.values():
        for constraint in table.constraints:
            if not isinstance(constraint, sqlalchemy.CheckConstraint):
                continue
            sql = str(constraint.sqltext)
            if _ENUM_IN_SHAPE_RE.match(sql) or _ENUM_ARRAY_SHAPE_RE.match(sql):
                names.add(constraint.name)
    return names


def test_every_metadata_enum_shaped_check_is_mapped_or_exempted():
    """No enum-shaped CHECK constraint can ship without parity coverage.

    Walks `Base.metadata` (the ORM's own live view of every declared
    CHECK, not a second hand-maintained list) for anything that
    structurally looks like a closed-set enum whitelist, then requires
    each one to be either in `_ENUM_CHECK_MAP` (tested for real, below) or
    `_NOT_ENUM_BACKED` (a documented reason it deliberately isn't). A
    newly added enum-shaped CHECK with neither fails HERE, by name — not
    via a missing parametrize case nobody noticed.
    """
    found = _metadata_enum_shaped_check_names()
    covered = set(_ENUM_CHECK_MAP) | set(_NOT_ENUM_BACKED)
    missing = found - covered
    assert not missing, (
        f"enum-shaped CHECK constraint(s) {sorted(missing)} are declared in "
        "Base.metadata but have no entry in _ENUM_CHECK_MAP or "
        "_NOT_ENUM_BACKED in this file — add one"
    )


@pytest.mark.parametrize(
    ("constraint_name", "enum_cls"),
    list(_ENUM_CHECK_MAP.items()),
    ids=list(_ENUM_CHECK_MAP.keys()),
)
def test_check_constraint_matches_enum(db_engine, constraint_name, enum_cls):
    """The live CHECK's allowed set and the enum's members are set-equal, both directions.

    Each direction is asserted separately (not a single `==`) so a failure
    names which side actually drifted: a value the CHECK allows that the
    enum doesn't declare (an out-of-band migration edit), vs. an enum
    member the CHECK doesn't allow yet (the far more common miss — a
    StrEnum extended without a matching migration, the exact defect class
    this test exists to catch before a live write hits the CHECK instead).
    """
    db_values = _live_check_values(db_engine, constraint_name)
    enum_values = {member.value for member in enum_cls}

    missing_from_enum = db_values - enum_values
    missing_from_check = enum_values - db_values

    assert not missing_from_enum, (
        f"{constraint_name}: CHECK allows {sorted(missing_from_enum)} that "
        f"{enum_cls.__name__} does not declare"
    )
    assert not missing_from_check, (
        f"{constraint_name}: {enum_cls.__name__} declares "
        f"{sorted(missing_from_check)} that the CHECK does not allow — a live "
        "write of that value will violate the constraint"
    )
