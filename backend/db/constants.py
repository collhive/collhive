import uuid
from enum import StrEnum

import sqlalchemy as sa

# Default database URLs — override via DATABASE_URL / TEST_DATABASE_URL env vars.
# Unix socket (no host) uses peer auth; no password required for local dev.
ENV_DATABASE_URL = "DATABASE_URL"
ENV_TEST_DATABASE_URL_SYNC = "TEST_DATABASE_URL"
ENV_TEST_DATABASE_URL_ASYNC = "TEST_DATABASE_URL_ASYNC"
DEFAULT_DB_URL_ASYNC = "postgresql+asyncpg:///collhive"
DEFAULT_DB_URL_SYNC = "postgresql+psycopg2:///collhive"
DEFAULT_TEST_DB_URL_ASYNC = "postgresql+asyncpg:///collhive_test"
DEFAULT_TEST_DB_URL_SYNC = "postgresql+psycopg2:///collhive_test"

# Reusable server_default for TIMESTAMPTZ columns.
NOW = sa.text("now()")


class UserRole(StrEnum):
    """``users.role`` — the fixed, two-value role every user has (migration 0107 replaced the
    ``roles`` table with it).

    admin — reaches the admin portal and its APIs, plus everything a
            ``user`` reaches.
    user  — reaches the employee chat surfaces only.

    The role decides which surfaces open; it grants no skills, personas or
    tools (access is persona connections filtered by the security profile).
    Backs ``ck_users_role``.
    """

    ADMIN = "admin"
    USER = "user"


class DetailLevel(StrEnum):
    """``users.detail_level`` / ``groups.detail_level`` - how technical an answer reads
    (NULL = not set: nothing is added to the prompt). Each value adds one fixed instruction
    to the answering prompt (``backend.constants.DETAIL_LEVEL_INSTRUCTIONS``). Backs
    ``ck_users_detail_level`` and ``ck_groups_detail_level`` (migration 0213).
    """

    PLAIN = "plain"
    BALANCED = "balanced"
    TECHNICAL = "technical"


class ProfileEffect(StrEnum):
    """What one security-profile list entry does.

    ``deny`` always wins. ``allow`` entries of a kind turn that kind into a
    whitelist — servers profile-wide, tools per server (an allow entry for a
    tool on server S whitelists S's tools only). Backs the two
    ``ck_security_profile_*_effect`` CHECKs (servers, tools — migration
    0105; the third, on the skill list, was dropped with it by 0109).
    """

    ALLOW = "allow"
    DENY = "deny"


class SessionTransport(StrEnum):
    COOKIE = "cookie"
    BEARER = "bearer"


class AuthSource(StrEnum):
    """``users.auth_source`` — how THIS user's identity was established.

    local — the account was created by a local-account flow (bootstrap admin,
            or a future admin-created local account) and authenticates with
            ``password_hash`` via ``POST /api/auth/local/login``.
    oidc  — the account was created by the SSO upsert path
            (``backend.services.auth_web.upsert_sso_user``) and authenticates
            only via the configured OIDC provider. Existing rows are
            backfilled to this value by migration 0097 — every user created
            before this feature shipped came through SSO.

    Distinct from ``TenantAuthSources`` below, which governs which LOGIN
    METHODS the tenant accepts at all — a user's own ``auth_source`` is which
    one THEIR account actually uses, and has no ``both`` value: one account,
    one identity source.
    """

    LOCAL = "local"
    OIDC = "oidc"


class TenantAuthSources(StrEnum):
    """``tenant_config.auth_sources`` — which login method(s) this tenant accepts.
    Governs whether the local email/password login endpoint
     and the SSO button are reachable at all; see ``AuthSource`` above for the
     per-user (not per-tenant) analogue.

     local — email/password only (the SSO endpoints still exist but the local
             login endpoint accepts every active local user).
     oidc  — SSO only. ``POST /api/auth/local/login`` rejects every user
             except the bootstrap admin (the OIDC-lockout recovery path —
             see ``backend.services.auth_local``).
     both  — both accepted; the login pages render the password form AND the
             SSO button.
    """

    LOCAL = "local"
    OIDC = "oidc"
    BOTH = "both"


class AuditStatus(StrEnum):
    SUCCESS = "success"
    RBAC_DENIED = "rbac_denied"
    CLARIFICATION_REQUESTED = "clarification_requested"
    POLICY_BLOCKED = "policy_blocked"
    # A pinned `library_skill` ai_step whose skill, or every
    # persona offering it to the owner, is disabled. Deliberately
    # distinct from RBAC_DENIED: this is a config/availability denial (fires
    # for every user connected to that persona, not one owner's access), not
    # an access-control one — an admin reading Audit Logs needs to tell
    # "connect this user to a persona" apart from "re-enable this
    # skill/persona".
    SKILL_UNAVAILABLE = "skill_unavailable"
    ERROR = "error"


class AuditErrorPhase(StrEnum):
    """Where a failed chat turn failed (``audit_tool_calls.error_phase``,
    migration 0199). NULL on every row that did not fail with an error."""

    ROUTING = "routing"
    MODEL = "model"
    TOOL = "tool"
    ANSWER = "answer"
    OTHER = "other"


class ToolAskMode(StrEnum):
    """A tool's own "Ask before running" setting (migration 0177;
    ``tool_ask_settings.mode``). Stored values only: a tool with no row is on
    **Default** and follows ``system_config.ask_before_tool``."""

    ASK = "ask"
    DONT_ASK = "dont_ask"


class ToolAskGrantSource(StrEnum):
    """Where a "don't ask again" grant was recorded or revoked: the
    employee's own card, their settings list, or an admin on the Users page."""

    CARD = "card"
    SETTINGS = "settings"
    ADMIN = "admin"


class AskBeforeTool(StrEnum):
    """The workspace default of ``system_config.ask_before_tool``:
    which tools on **Default** ask the employee before they run in chat.
    ``WRITE_TOOLS``: every tool not classified read-only (unclassified
    included). ``DESTRUCTIVE_ONLY``: tools classified destructive.
    ``NEVER``: none."""

    WRITE_TOOLS = "write_tools"
    DESTRUCTIVE_ONLY = "destructive_only"
    NEVER = "never"


class ToolErrorPolicy(StrEnum):
    """Admin-configurable ``system_config.tool_error_policy``.

    Governs how ``PersonaSubagent._execute_skill_call`` reacts when a dispatched
    tool call fails:

      - ``TERMINATE`` — a tool error ends the turn immediately (earlier
        behaviour, unchanged).
      - ``RETRY_READ_ONLY`` (default) — the sanitized error is fed back to the
        model via ``ModelRetry`` ONLY when the failed tool's declared row is
        classified read-only (``skill_tools.mutating is False``
        moved off ``skills.mutating``). ``True`` or ``None``
        (unclassified) still terminates — fail-safe, mirrors the automation
        autonomy-ceiling rule.
      - ``RETRY_ALL`` — any tool error is fed back, including on mutating
        skills. Explicit admin opt-in; the re-applied-side-effect risk is
        theirs.

    See ARCHITECTURE.md "Tool-error policy (Designed)".
    """

    TERMINATE = "terminate"
    RETRY_READ_ONLY = "retry_read_only"
    RETRY_ALL = "retry_all"


class AuditStepStatus(StrEnum):
    """Per-call outcome for ``audit_tool_call_steps`` rows.

    Deliberately NOT the same set as ``AuditStatus``: a step is always a single
    tool-call attempt (no ``clarification_requested``/``policy_blocked`` — those
    are turn-level outcomes that mean the turn never reached a tool call), and
    adds ``autonomy_denied`` for the per-call autonomy-ceiling gate.

    ``undeclared_tool_denied`` (``skill_tools`` made the SOLE
    source — no more legacy single-binding fallback, ``Skill`` no
    longer carries any tool binding of its own) — the per-call gate rejected
    a dispatch whose ``(mcp_server_id, mcp_tool)`` pair is not (or is no
    longer) in the skill's declared tool set (``skill_tools``). Structurally
    this should be unreachable in normal operation — only tools actually
    registered as pydantic-ai ``Tool``s at turn start can be selected by the
    model in the first place — but the per-call re-check exists for the same
    reason RBAC is re-checked on every call rather than once per turn: the
    declared set can change mid-turn (an admin edits it between calls), and a
    chokepoint that only checked once at turn start would miss that.
    """

    SUCCESS = "success"
    RBAC_DENIED = "rbac_denied"
    AUTONOMY_DENIED = "autonomy_denied"
    ERROR = "error"
    UNDECLARED_TOOL_DENIED = "undeclared_tool_denied"


class TraceEventType(StrEnum):
    GROUP_ROUTED = "group_routed"
    CLARIFICATION_REQUESTED = "clarification_requested"
    RBAC_CHECK = "rbac_check"
    RBAC_DENIED = "rbac_denied"
    SKILL_SELECTED = "skill_selected"
    IDENTITY_PROXIED = "identity_proxied"
    TOOL_CALLED = "tool_called"
    TOOL_RESULT = "tool_result"
    RESPONSE_SYNTHESIZED = "response_synthesized"
    ERROR = "error"
    DIRECT_ANSWER = "direct_answer"
    LLM_RETRYING = "llm_retrying"
    LLM_FALLBACK = "llm_fallback"
    LLM_REQUEST_PAYLOAD = "llm_request_payload"
    LLM_RESPONSE_PAYLOAD = "llm_response_payload"
    OUTPUT_VALIDATION_RETRY = "output_validation_retry"
    POLICY_BLOCKED = "policy_blocked"
    AUTONOMY_DENIED = "autonomy_denied"
    STEP_LIMIT_REACHED = "step_limit_reached"
    ADMIN_CONFIRM = "admin_confirm"
    UNDECLARED_TOOL_DENIED = "undeclared_tool_denied"
    # See AuditStatus.SKILL_UNAVAILABLE above.
    SKILL_UNAVAILABLE = "skill_unavailable"
    # A `consult_persona` handoff attempt.
    # Emitted twice per attempt: once with payload status="started" before
    # the nested PersonaSubagent.run, once at the end with status one of
    # "success" / "rbac_denied" / "error" / "limit" — see
    # backend/api/schemas/trace_payloads.py::PersonaConsultedPayload.
    PERSONA_CONSULTED = "persona_consulted"
    # A persona called one of its ATTACHED tools
    # (no skill involved); `skill_selected`'s twin, emitted only after the
    # access check (`check_tool_access`) allowed the call.
    TOOL_SELECTED = "tool_selected"
    # The repeat-call guard caught an identical tool call (same
    # server + tool + normalised arguments) within one subagent run: it was
    # replayed, refused (a write tool) or ended the loop. Nothing was
    # dispatched, so no `tool_called`/`tool_result` accompanies it.
    TOOL_CALL_DEDUPLICATED = "tool_call_deduplicated"
    # The chat turn ended with an `error` frame: payload
    # `{code}` (the frame's code; `skill_id` when the turn invoked one). A
    # reloaded prompt's ↻ Retry is decided from it (`retry_eligibility`,
    # through `ERROR_CODE_RETRYABLE`). Written by `backend/api/chat.py`.
    TURN_ERROR = "turn_error"
    # A final answer failed AFTER text reached the client and
    # was regenerated once, tools-free, after a `stream_reset` frame told the
    # client to discard the partial text. Payload `{reason, model, from_model,
    # to_model, status_code, error}` — `reason` connection_dropped |
    # model_error, `model` backup | same. Written by
    # `backend.agents.llm.regenerate_final_answer`.
    LLM_STREAM_REGENERATED = "llm_stream_regenerated"
    # Migration 0125 — the fallback walk did NOT call a
    # backup of the expanded list: payload `{model, reason,
    # via_chain}`, `reason` model_disabled | provider_disabled | unavailable
    # | attachments_unreadable. Its own type, not `llm_fallback` with a
    # flag: `llm_fallback` drives the always-sent `recovery` frame's
    # "switched to the backup model" line, and a skip switches nothing.
    LLM_FALLBACK_SKIPPED = "llm_fallback_skipped"
    # Migration 0128 — the models one agent step and purpose
    # called, written once when the step ends by `backend.agents.llm`'s
    # `ModelStep`: payload `{purpose, models: [{display_name, identifier,
    # provider, role, backup_position?, via_chain?, calls, retries,
    # failed}], usage: [{input_tokens, output_tokens, requests}]}` — `usage`
    # aligned with `models`, persisted always, streamed only to a DEBUG turn.
    LLM_STEP_MODELS = "llm_step_models"
    # Migration 0129 — the tool loop paused at the turn's soft
    # tool-call limit to ask the employee whether to continue (once per
    # answer): payload `{calls_made, soft_limit, hard_limit, outcome}`,
    # `outcome` continue | stop | timeout. Written by the chokepoint
    # (`backend/agents/groups/base.py::_enforce_tool_budget`).
    TOOL_LIMIT_PAUSED = "tool_limit_paused"
    # Migration 0135 — an execution-environment
    # session started (`{session_id, environment_id, environment, owner}`),
    # ended (`... reason`, an `EnvironmentSessionEndReason`), or was refused
    # at a ceiling (`{environment_id, environment, ceiling: environment |
    # global, limit}`). Written by `backend/environments/dispatch.py` and
    # `backend/services/environment_sessions.py`; outside a tool call
    # (a deletion, the reconcile) the row's `audit_event_id` is the session id.
    ENVIRONMENT_SESSION_STARTED = "environment_session_started"
    ENVIRONMENT_SESSION_ENDED = "environment_session_ended"
    ENVIRONMENT_SESSION_REFUSED = "environment_session_refused"
    # Migration 0136 — a permanent provider refusal (402
    # credits, 403 card required, 401 key, 404 unknown model) survived the
    # backup walk: payload `{model, model_display_name, status_code,
    # provider_code, category, message}`, `category` billing | auth |
    # forbidden | not_found | rejected, `message` the provider's own text
    # (bounded). Written by `backend.agents.llm._walk_backups`; shown only
    # where trace events are (Detailed view / debug) — the employee's error
    # text never carries it.
    LLM_REFUSED = "llm_refused"
    # Migration 0138 — a file copied INTO a sandbox's
    # /work/in (payload `{session_id, name, size, media_type, source}`,
    # `source` turn | import) and a file delivered OUT of its /work/out with
    # the answer (same shape; `source` is turn). Written by
    # `backend.environments.dispatch`, actor `environment`.
    ENVIRONMENT_FILE_IN = "environment_file_in"
    ENVIRONMENT_FILE_OUT = "environment_file_out"
    # Migration 0151 — a final answer ended on the model's
    # output limit (`finish_reason == 'length'`) after some text: kept as the
    # answer and marked cut off. Payload `{model, model_display_name,
    # output_tokens, purpose}`; written by `backend.agents.llm` (a chat
    # turn, a consult, an automation step, the Admin Assistant) and by the
    # chat Continue turn. Never regenerated, never a retry — see ARCHITECTURE
    # "Cut-off answers".
    ANSWER_CUT_OFF = "answer_cut_off"
    # Migration 0151 — the first row of a Continue turn's own
    # audit id (payload `{message_id}`): marks that attempt as a Continue so
    # `retry_eligibility` never reads it as an attempt of the prompt.
    ANSWER_CONTINUED = "answer_continued"
    # Migration 0152 — the first row of a resumed turn's own audit
    # id (payload `{calls, persona_id}`): the failed attempt's tool calls were
    # replayed to the model, none dispatched again. Unlike `answer_continued`
    # this IS an attempt of the prompt (`retry_eligibility` reads it as one).
    TURN_RESUMED = "turn_resumed"
    # Migration 0153 — the user stopped the turn (Stop). Payload
    # `{phase, calls}`, `phase` queued | tools | writing: where the turn was
    # (waiting for a slot; between or during tool calls; writing the answer).
    # Written by `backend/api/chat.py` on the stopped turn's own audit id.
    TURN_STOPPED = "turn_stopped"
    # Migration 0155 — the turn paused and released its
    # task: it waits for the employee (soft tool-call limit) or for their
    # desktop. Payload `{reason, calls_made, soft_limit, hard_limit}` (the
    # limits only for `tool_limit`). Written on the pausing attempt's own audit
    # id; the attempt that resumes it writes `turn_resumed` as any resume does.
    TURN_PAUSED = "turn_paused"
    # Migration 0165 — the history one model call (one attempt,
    # a backup's included) was sent: payload `{call, messages_sent,
    # messages_available, estimated_tokens, room_tokens, ratio, ratio_source,
    # model, model_identifier, model_id, trimmed}` - counts and sizes only, never
    # message text. `call` routing | persona_run | continue | regenerate
    # | synthesis; `room_tokens` null when the model has no recorded context
    # window; `ratio_source` measured | default. plus
    # `skipped_unreadable: {count, sequences}` (sequences capped at 50) only when the
    # load left out messages it could not decrypt - ids/sequences, never text.
    # Written by
    # `backend.agents.llm` through the ordinary trace writer.
    HISTORY_FIT = "history_fit"
    # Migration 0168 — the employee answered (or skipped, or let
    # expire) a question the ``ask_user`` tool put to them: payload
    # `{question, options, multiple, allow_other, outcome, answer, other_text}`,
    # `outcome` answered | skipped | expired. Written by the attempt that
    # resumes the paused turn (the supervisor, next to `turn_resumed`).
    USER_CHOICE = "user_choice"
    # Migration 0172 — older messages were summarised into the
    # conversation's rolling summary because a call could not carry them:
    # payload `{call, scope, from_sequence, through_sequence, messages_summarised,
    # batches, summary_tokens_before, summary_tokens_after, input_tokens_estimate,
    # first, reactive, partial, marker_sequence, model, model_id}` - ranges and
    # sizes only, NEVER the summary text. `scope` conversation | admin. Written by `backend.services
    # .conversation_summary` through the ordinary trace writer.
    CONVERSATION_SUMMARISED = "conversation_summarised"
    # Migration 0172 — a summary update failed (no model, the model
    # failed, nothing came back): the turn went on as before, the dropped
    # messages dropped. Payload `{call, scope, reason, from_sequence,
    # through_sequence, reactive}`; `reason` no_model | model_error | empty | race.
    CONVERSATION_SUMMARY_FAILED = "conversation_summary_failed"
    # Migration 0173 — an old tool result was replaced by a short
    # stub in the context of a tool loop, because the context passed 60% of the
    # called model's window: payload `{tool, tool_call_id, call, full_chars,
    # sent_chars, stub_chars, estimated_tokens, threshold_tokens}` - the tool's
    # model-facing name, the engine's call id, the `read_more` id of the stored
    # result, and sizes; NEVER the result's text. Written by
    # `backend.agents.tool_loop_compaction`, actor `subagent`; one per stubbed result.
    TOOL_RESULT_COMPACTED = "tool_result_compacted"
    # Migration 0175 — one call of a service's tool.
    # Stored payload `{call_id, service_id, service, tool, revision_id,
    # source_hash, outcome, duration_ms, admin: {...}}`; `outcome` ok |
    # tool_error | credential_rejected | crash | result_too_large | timeout |
    # output_limit | sandbox_destroyed | start_failed | busy | refused | failed
    # (the runner could not run the call) | files_refused (the call succeeded but a
    # file it sent broke a limit: nothing was delivered) | cancelled (the turn was
    # stopped). A call also records `files_read: [{token, name, size}]` and `files_sent:
    # [{name, size, content_type}]` (each only when non-empty, streamed and stored):
    # names, sizes and types, NEVER a file's bytes.
    # The `admin` part (the call's `context.log` lines and a crash's type, message
    # and traceback, the exit code and a scrubbed stderr tail) is NEVER streamed
    # in a chat frame and is dropped from a conversation's reloaded trace; only
    # the audit trail keeps it. Never the credential, a uid or an argument value.
    # Written by `backend/environments/service_dispatch.py` through
    # `write_trace_event_streamed_as`.
    SERVICE_CALL = "service_call"
    # Migration 0215 (live view) - an environment's declared tool streamed a live view: payload
    # `{call_id, environment_id, environment, tool, channel, frames_sent, frames_dropped,
    # texts_sent, texts_dropped, bytes, duration_seconds, kept_frame?: {name, size}}`. Counts
    # only, never a caption or an image. (A service's counts ride on its `service_call` row as
    # `live_view`.) Written by `backend/environments/dispatch.py`.
    ENVIRONMENT_LIVE_VIEW = "environment_live_view"
    # Migration 0177 — the employee approved, declined or let
    # expire a tool's "ask before running" card: payload `{call_id, prompt_id,
    # server, tool, arguments, outcome}`, `outcome` approved | declined |
    # expired. Written by the attempt that resumes the paused turn (the
    # supervisor, next to `turn_resumed`).
    TOOL_CONFIRM = "tool_confirm"
    # Migration 0193 — an employee's "don't ask again" grant for one
    # tool was recorded or revoked: payload `{user_id, mcp_server_id, server, tool,
    # source}`, `source` card | settings | admin. A card grant is written by the
    # attempt that resumes the turn (parented on its audit id); a revoke outside a turn
    # is parented on the grant's own id and writes no `audit_tool_calls` row.
    TOOL_ASK_GRANTED = "tool_ask_granted"
    TOOL_ASK_REVOKED = "tool_ask_revoked"
    # Migration 0197 — an employee renamed an automation they own or the
    # instance of one an admin shared: payload `{kind, automation_id, instance_id,
    # old_name, new_name, conversations_renamed}`, `kind` own | instance. Parented on the
    # automation's id (no `audit_tool_calls` row: a rename is not a tool call), actor `user`.
    AUTOMATION_RENAMED = "automation_renamed"


class AnswerCheckStatus(StrEnum):
    """``message_answer_checks.status``: a check in progress (the claim) or finished (the
    verdict is stored)."""

    RUNNING = "running"
    DONE = "done"


class TurnStatus(StrEnum):
    """A chat turn's explicit state on its prompt (``messages.turn_status``;
    The prompt is stored and waits for
    a slot. ``RUNNING``: the turn runs (the heartbeat proves it is alive).
    ``PAUSED``: the turn waits for the employee or their desktop and holds no
    task, slot or connection (``turn_wait_reason`` says for what).
    ``ENDED``:
    the attempt is over, however it ended. NULL on a prompt stored
    and on every assistant message."""

    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    ENDED = "ended"


class ConversationActivity(StrEnum):
    """What a conversation's sidebar dot says. Derived,
    never stored (``backend.services.conversation_activity``): ``BUSY`` (a turn
    is queued or running), ``NEEDS_INPUT`` (paused: the soft tool-call limit's
    question or the desktop app), ``READY`` (the latest turn ended with an
    answer the owner has not seen), ``FAILED`` (ended with an error, unseen),
    ``STOPPED`` (the owner stopped it, unseen). No dot (``None``): nothing to
    report, or already seen."""

    BUSY = "busy"
    NEEDS_INPUT = "needs_input"
    READY = "ready"
    FAILED = "failed"
    STOPPED = "stopped"


class TurnWaitReason(StrEnum):
    """Why a paused chat turn waits (``messages.turn_wait_reason``,
    migration 0155). ``TOOL_LIMIT``: the persona's soft tool-call
    limit asked the employee whether to go on. ``DESKTOP``: a local-tool call
    needs the CollHive desktop app and none is connected. NULL unless the turn is
    ``paused``."""

    TOOL_LIMIT = "tool_limit"
    DESKTOP = "desktop"
    # The ``ask_user`` tool asked the employee to
    # choose between options and the turn waits for the answer (24 h at most).
    USER_CHOICE = "user_choice"
    # A tool that asks before running is about to be
    # called and the turn waits for the employee's Approve / Decline (24 h at
    # most; no answer counts as Decline).
    TOOL_CONFIRM = "tool_confirm"


class CopiedAnswerStatus(StrEnum):
    """What a reply COPIED by a branch was in its source
    (``messages.copied_answer_status``), kept because the live markers come from an
    audit row a copy does not carry. NULL on every other message."""

    ERROR = "error"
    CLARIFICATION = "clarification"
    # A reply the Answer check never reviews (a policy-blocked or skill-unavailable reply
    # of the source): drawn as an ordinary reply, branchable, but offers no check.
    NOT_CHECKABLE = "not_checkable"


class CutOffReason(StrEnum):
    """Why an answer was cut off (``messages.cut_off_reason``, the
    wire's ``cut_off_reason``). ``LENGTH``: the model reached its output limit
    — Continue can finish it. ``CONTEXT_WINDOW``: the provider stopped it
    because the conversation filled the model's context window
    (Anthropic/Bedrock ``model_context_window_exceeded``, which pydantic-ai
    maps to ``length`` too) — Continue would hit the same wall, so only Retry
    / a new conversation is offered."""

    LENGTH = "length"
    CONTEXT_WINDOW = "context_window"
    # The user pressed Stop while the answer was being written -
    # the partial text is kept. Continue (the `continue_of` link) and Retry.
    STOPPED = "stopped"


class AdminActionStatus(StrEnum):
    DRAFTED = "drafted"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    FAILED = "failed"


class AdminActionType(StrEnum):
    SKILL_DRAFTED = "skill_drafted"
    SKILL_CONFIRMED = "skill_confirmed"
    RBAC_SUGGESTED = "rbac_suggested"
    RBAC_CONFIRMED = "rbac_confirmed"
    MCP_DISCOVERED = "mcp_discovered"
    CONFIG_FIX_APPLIED = "config_fix_applied"
    AGENT_DRAFT = "agent_draft"
    PROVIDER_DELETED = "provider_deleted"
    MODEL_CREATED = "model_created"
    MODEL_UPDATED = "model_updated"
    MODEL_DELETED = "model_deleted"
    WRAPPER_CREATED = "wrapper_created"
    WRAPPER_UPDATED = "wrapper_updated"
    WRAPPER_DELETED = "wrapper_deleted"
    WRAPPER_DISCOVERY_DRAFTED = "wrapper_discovery_drafted"
    WRAPPER_OPERATION_TESTED = "wrapper_operation_tested"
    ROLE_CREATED = "role_created"
    ROLE_UPDATED = "role_updated"
    ROLE_DELETED = "role_deleted"
    LOCAL_SERVER_CREATED = "local_server_created"
    LOCAL_SERVER_UPDATED = "local_server_updated"
    LOCAL_SERVER_DELETED = "local_server_deleted"
    LOCAL_SERVER_TOOLS_PROMOTED = "local_server_tools_promoted"
    CHAT_POLICY_UPDATED = "chat_policy_updated"
    AUTOMATION_BLOCK_CREATED = "automation_block_created"
    AUTOMATION_BLOCK_UPDATED = "automation_block_updated"
    AUTOMATION_BLOCK_DELETED = "automation_block_deleted"
    PERSONA_CREATED = "persona_created"
    PERSONA_UPDATED = "persona_updated"
    PERSONA_DELETED = "persona_deleted"
    PERSONA_SKILL_ATTACHED = "persona_skill_attached"
    PERSONA_SKILL_DETACHED = "persona_skill_detached"
    PERSONA_GRANTED = "persona_granted"
    PERSONA_REVOKED = "persona_revoked"
    BLUEPRINT_CREATED = "blueprint_created"
    BLUEPRINT_UPDATED = "blueprint_updated"
    BLUEPRINT_DELETED = "blueprint_deleted"
    BLUEPRINT_PUBLISHED = "blueprint_published"
    BLUEPRINT_UNPUBLISHED = "blueprint_unpublished"
    PERSONA_AUTOMATION_ATTACHED = "persona_automation_attached"
    PERSONA_AUTOMATION_DETACHED = "persona_automation_detached"
    USER_CREATED = "user_created"
    USER_CREDENTIAL_RESET = "user_credential_reset"
    USER_DEACTIVATED = "user_deactivated"
    USER_REACTIVATED = "user_reactivated"
    USER_ROLE_CHANGED = "user_role_changed"
    USER_DELETED = "user_deleted"
    USER_PERSONA_CONNECTED = "user_persona_connected"
    USER_PERSONA_DISCONNECTED = "user_persona_disconnected"
    SECURITY_PROFILE_CREATED = "security_profile_created"
    SECURITY_PROFILE_UPDATED = "security_profile_updated"
    SECURITY_PROFILE_DELETED = "security_profile_deleted"
    USER_SECURITY_PROFILE_CHANGED = "user_security_profile_changed"
    # `persona_servers` writes.
    PERSONA_SERVER_ATTACHED = "persona_server_attached"
    PERSONA_SERVER_UPDATED = "persona_server_updated"
    PERSONA_SERVER_DETACHED = "persona_server_detached"
    # An admin set a user's debug grant.
    USER_DEBUG_ENABLED_CHANGED = "user_debug_enabled_changed"
    # An admin set what a user sees of usage.
    USER_USAGE_VISIBILITY_CHANGED = "user_usage_visibility_changed"
    # An admin set or cleared a user's answer detail level.
    USER_DETAIL_LEVEL_CHANGED = "user_detail_level_changed"
    # Named model chains.
    MODEL_CHAIN_CREATED = "model_chain_created"
    MODEL_CHAIN_UPDATED = "model_chain_updated"
    MODEL_CHAIN_DELETED = "model_chain_deleted"
    # Execution environments.
    EXECUTION_ENVIRONMENT_CREATED = "execution_environment_created"
    EXECUTION_ENVIRONMENT_UPDATED = "execution_environment_updated"
    EXECUTION_ENVIRONMENT_DELETED = "execution_environment_deleted"
    # An admin asked for an
    # environment's image build (an automatic build on save is recorded on
    # the save's own *_created / *_updated row, as `build_id`) or test run.
    EXECUTION_ENVIRONMENT_BUILD_REQUESTED = "execution_environment_build_requested"
    EXECUTION_ENVIRONMENT_TEST_REQUESTED = "execution_environment_test_requested"
    # An admin stopped a running sandbox.
    ENVIRONMENT_SESSION_STOPPED = "environment_session_stopped"
    # An admin restarted the background processes (daemons) of a running sandbox.
    ENVIRONMENT_SESSION_DAEMONS_RESTARTED = "environment_session_daemons_restarted"
    # An admin changed a built-in tool's settings.
    BUILTIN_TOOL_SETTINGS_UPDATED = "builtin_tool_settings_updated"
    # An admin deleted a user's environment helper.
    ENVIRONMENT_HELPER_DELETED = "environment_helper_deleted"
    # Services.
    SERVICE_CREATED = "service_created"
    SERVICE_UPDATED = "service_updated"
    SERVICE_DELETED = "service_deleted"
    SERVICE_BUILD_REQUESTED = "service_build_requested"
    # An admin re-ran tool extraction.
    SERVICE_REVISION_REQUESTED = "service_revision_requested"
    # Authoring.
    SERVICE_PUBLISHED = "service_published"
    SERVICE_SECRET_SET = "service_secret_set"
    SERVICE_SECRET_CLEARED = "service_secret_cleared"
    # A workspace's secret setting set or cleared (by name only), and an admin's value for an
    # ordinary setting of a workspace or a service changed or reset by an update.
    ENVIRONMENT_SECRET_SET = "environment_secret_set"
    ENVIRONMENT_SECRET_CLEARED = "environment_secret_cleared"
    DEFINITION_SETTING_CHANGED = "definition_setting_changed"
    DEFINITION_SETTING_RESET = "definition_setting_reset"
    SERVICE_TRIED = "service_tried"
    SERVICE_CONTAINER_STOPPED = "service_container_stopped"
    # An admin set a tool's own "Ask before running"
    # setting; an employee pre-approved tools for a step of their own automation.
    TOOL_ASK_MODE_CHANGED = "tool_ask_mode_changed"
    AUTOMATION_STEP_TOOLS_APPROVED = "automation_step_tools_approved"
    # An admin imported a definition.
    DEFINITION_IMPORTED = "definition_imported"
    # Definition sources and updates.
    DEFINITION_SOURCE_CREATED = "definition_source_created"
    DEFINITION_SOURCE_UPDATED = "definition_source_updated"
    DEFINITION_SOURCE_DELETED = "definition_source_deleted"
    DEFINITION_SOURCE_TOKEN_SET = "definition_source_token_set"
    DEFINITION_SOURCE_TOKEN_CLEARED = "definition_source_token_cleared"
    DEFINITION_UPDATED = "definition_updated"
    # A stdio MCP service's per-tool settings,
    # and tools read with an admin's own credential.
    SERVICE_TOOL_SETTINGS_UPDATED = "service_tool_settings_updated"
    SERVICE_TOOLS_READ = "service_tools_read"
    # An admin ended an employee's kept-open process.
    SERVICE_SESSION_ENDED = "service_session_ended"
    # An admin restarted a service's daemons (cleared what was given up on, ended its containers).
    SERVICE_DAEMONS_RESTARTED = "service_daemons_restarted"
    # Sandbox runners, and a record moved to another one.
    SANDBOX_RUNNER_CREATED = "sandbox_runner_created"
    SANDBOX_RUNNER_UPDATED = "sandbox_runner_updated"
    SANDBOX_RUNNER_DELETED = "sandbox_runner_deleted"
    SANDBOX_RUNNER_TOKEN_SET = "sandbox_runner_token_set"
    SANDBOX_RUNNER_TOKEN_CLEARED = "sandbox_runner_token_cleared"
    SANDBOX_RUNNER_DEFAULT_CHANGED = "sandbox_runner_default_changed"
    ENVIRONMENT_RUNNER_CHANGED = "environment_runner_changed"
    SERVICE_RUNNER_CHANGED = "service_runner_changed"
    # A service's data folder switched on or off, or its size changed (one row per change), and
    # its stored data deleted by an admin.
    SERVICE_STORAGE_CHANGED = "service_storage_changed"
    SERVICE_STORAGE_DELETED = "service_storage_deleted"
    # A service's ``forget_user`` hook finally ran for a deleted employee (one row per job):
    # service id and user id, so the erasure is traceable.
    SERVICE_USER_DATA_FORGOTTEN = "service_user_data_forgotten"
    # Admin groups.
    GROUP_CREATED = "group_created"
    GROUP_RENAMED = "group_renamed"
    GROUP_DELETED = "group_deleted"
    GROUP_MEMBER_ADDED = "group_member_added"
    GROUP_MEMBER_REMOVED = "group_member_removed"
    GROUP_PERSONA_CONNECTED = "group_persona_connected"
    GROUP_PERSONA_DISCONNECTED = "group_persona_disconnected"
    GROUP_SECURITY_PROFILE_CHANGED = "group_security_profile_changed"
    GROUP_PRECEDENCE_CHANGED = "group_precedence_changed"
    GROUP_DEBUG_ENABLED_CHANGED = "group_debug_enabled_changed"
    GROUP_USAGE_VISIBILITY_CHANGED = "group_usage_visibility_changed"
    # An admin set or cleared a group's answer detail level.
    GROUP_DETAIL_LEVEL_CHANGED = "group_detail_level_changed"
    GROUP_ADMIN_FLAG_CHANGED = "group_admin_flag_changed"
    # An admin revoked an employee's "don't ask again" grant.
    TOOL_ASK_GRANT_REVOKED = "tool_ask_grant_revoked"


class ServiceLifecycle(StrEnum):
    """``services.lifecycle`` (migration 0182): how a service's process
    lives between calls. ``per_call`` starts a fresh one for every call; ``per_user`` keeps
    one per (employee, credential, version, settings) and reuses it. Only a service whose
    runtime serves sessions may be ``per_user`` (a rule of the service layer, not of the
    CHECK). The enum has room for ``per_conversation``: it is not a value yet."""

    PER_CALL = "per_call"
    PER_USER = "per_user"


class ServiceNetworkAccess(StrEnum):
    """``services.network_access`` (migration 0184): what a service's sandbox may
    reach. ``none``: nothing (the allowlist is empty). ``allowlist``: only the listed
    destinations (at least one). ``public_web``: any public website on ports 80 and 443, the
    rule an environment sandbox gets (the allowlist is empty; the service has no secret and no
    auth, the credential guard)."""

    NONE = "none"
    ALLOWLIST = "allowlist"
    PUBLIC_WEB = "public_web"


class DefinitionKind(StrEnum):
    """``definition_imports.kind`` (migration 0179): what a
    definition describes - an execution environment or a service."""

    WORKSPACE = "workspace"
    SERVICE = "service"


class DefinitionImportAction(StrEnum):
    """``definition_imports.action`` (migration 0180): a first
    import of a definition, or an update of a record from a newer version."""

    IMPORT = "import"
    UPDATE = "update"


class EnvironmentBuildStatus(StrEnum):
    """``environment_builds.status`` (migration 0132)."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class ServiceRuntime(StrEnum):
    """``services.runtime`` (migration 0170); immutable after create."""

    PYTHON = "python"
    NODE = "node"
    # The service's source is a launch spec naming an
    # existing stdio MCP server, which CollHive's bridge runs once per call.
    STDIO_MCP = "stdio_mcp"


class StreamKind(StrEnum):
    """What a live view may carry (a definition's ``stream.kinds``): ``video`` is JPEG frames
    (MJPEG), ``text`` a short status line. A closed set."""

    VIDEO = "video"
    TEXT = "text"


class ServiceRevisionStatus(StrEnum):
    """``service_revisions.status`` (migration 0170)."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class ServiceContainerStatus(StrEnum):
    """``service_containers.status`` (migration 0175):
    ``starting`` (the row is the reservation, the sandbox is being created and
    the code written) -> ``running`` (``sandbox_id`` set) -> ``ended``."""

    STARTING = "starting"
    RUNNING = "running"
    ENDED = "ended"


class ServiceContainerEndReason(StrEnum):
    """``service_containers.ended_reason``."""

    # The runner's lease ended it: idle too long, or past its max lifetime.
    IDLE = "idle"
    LIFETIME = "lifetime"
    # The runner no longer has the sandbox, for no reason the backend knows.
    GONE = "gone"
    # The sandbox could not be started, or its code not written.
    START_FAILED = "start_failed"
    # A call had to destroy it (a uid that could not be cleaned up), or it was
    # lost during a call.
    FORCE_STOPPED = "force_stopped"
    # The service's network allowlist or concurrent-call cap changed: a fresh
    # container serves new calls and this one idles out.
    REPLACED = "replaced"
    # The service was deleted, or disabled.
    SERVICE_DELETED = "service_deleted"
    # An admin stopped it from the running-sandboxes list.
    ADMIN_STOPPED = "admin_stopped"


class EnvironmentTestStatus(StrEnum):
    """``environment_tests.status`` (migration 0132)."""

    QUEUED = "queued"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"


class EnvironmentSessionStatus(StrEnum):
    """``environment_sessions.status`` (migration 0135):
    ``starting`` (the row is the reservation, the sandbox is being created)
    -> ``running`` (``sandbox_id`` set) -> ``ended`` (``ended_reason`` says
    why). A partial unique index allows one session per owner and
    environment that is not ``ended``."""

    STARTING = "starting"
    RUNNING = "running"
    ENDED = "ended"


class EnvironmentSessionEndReason(StrEnum):
    """``environment_sessions.ended_reason``."""

    # The model called session_end.
    SESSION_END = "session_end"
    # The runner's lease ended it: idle too long, or past its max lifetime.
    IDLE = "idle"
    LIFETIME = "lifetime"
    # A stopped command could not be cleaned up, so the runner destroyed the
    # sandbox (exec outcome ``sandbox_destroyed``).
    FORCE_STOPPED = "force_stopped"
    # Its conversation was deleted (by the employee, or by retention).
    CONVERSATION_DELETED = "conversation_deleted"
    # Its automation run finished.
    RUN_FINISHED = "run_finished"
    # The sandbox could not be started.
    START_FAILED = "start_failed"
    # The runner no longer has the sandbox, for no reason the backend knows.
    GONE = "gone"
    # Its environment was deleted.
    ENVIRONMENT_DELETED = "environment_deleted"
    # An admin stopped it from the running-sandboxes list.
    ADMIN_STOPPED = "admin_stopped"


class AdminResolutionStatus(StrEnum):
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    FAILED = "failed"


class DetailedViewMode(StrEnum):
    LOCKED_ON = "locked_on"
    DEFAULT_ON = "default_on"
    DEFAULT_OFF = "default_off"
    LOCKED_OFF = "locked_off"


class McpServerKind(StrEnum):
    NATIVE_MCP = "native_mcp"
    WRAPPER = "wrapper"
    LOCAL = "local"
    # An on-demand execution
    # environment — a sidecar ``execution_environments`` row plus its
    # ``environment_tools``; the manifest is synthesised
    # (``backend/environments/manifest.py``). No ``base_url``.
    ENVIRONMENT = "environment"
    # THE built-in tools
    # server — one row, seeded at boot; its manifest is synthesised from the
    # ``BuiltinTool`` registry (``backend/builtin_tools``). No ``base_url``.
    BUILTIN = "builtin"
    # An admin-written tool function
    # (Python or Node.js) run as the employee in a sandbox - a sidecar
    # ``services`` row plus ``service_revisions``; the manifest is synthesised
    # from the active revision (``backend/environments/service_manifest.py``).
    # No ``base_url``.
    SERVICE = "service"


class BuiltinTool(StrEnum):
    """The built-in tools (decision 2026-10-20): tools that ship
    with the product and run in-process, exposed as the tools of the one
    ``kind='builtin'`` server. Adding a tool is one member here plus one
    entry in ``backend/builtin_tools/registry.py`` (and a settings model if
    it has settings); ``ck_builtin_tool_settings_tool`` mirrors this set, so
    a new member also needs a migration widening that CHECK."""

    DOWNLOAD_FILE = "download_file"
    # The chat skill tools — an employee's
    # own personal skills on the persona making the call.
    LIST_MY_SKILLS = "list_my_skills"
    READ_MY_SKILL = "read_my_skill"
    CREATE_MY_SKILL = "create_my_skill"
    UPDATE_MY_SKILL = "update_my_skill"
    DELETE_MY_SKILL = "delete_my_skill"
    # The helper library tools — scripts the
    # model keeps for itself per user x persona x environment.
    SAVE_HELPER = "save_helper"
    DELETE_HELPER = "delete_helper"
    # The model proposes the employee's next
    # message; the chat composer shows it as a ghost the employee may accept.
    SUGGEST_NEXT_PROMPT = "suggest_next_prompt"
    # The model asks the employee to choose
    # between options mid-turn; the turn pauses until they answer.
    ASK_USER = "ask_user"
    # The chat automation tools - an employee's
    # own scheduled automations on the persona making the call.
    LIST_MY_AUTOMATIONS = "list_my_automations"
    READ_MY_AUTOMATION = "read_my_automation"
    CREATE_MY_AUTOMATION = "create_my_automation"
    UPDATE_MY_AUTOMATION = "update_my_automation"
    DELETE_MY_AUTOMATION = "delete_my_automation"
    # The model offers a chip under its answer
    # that asks the assistant to save what just happened as a skill or an automation.
    SUGGEST_SAVE_AS = "suggest_save_as"


class SaveAsKind(StrEnum):
    """What ``suggest_save_as`` offers to save: the create tool of
    the same name must be attached to the persona (no dead end)."""

    SKILL = "skill"
    AUTOMATION = "automation"


class EnvironmentBuiltinTool(StrEnum):
    """The tool names every execution environment's synthesised manifest
    reserves. ``session_start``/``session_end``/
    ``read_file``/``write_file`` are always in the manifest; ``exec`` only
    when the environment's ``exec_tool_enabled`` is on — but every name is
    reserved regardless, so an admin-declared tool can never take one
    (``ck_environment_tools_name``, migration 0130, mirrors this set). The
    input schemas and annotations live in ONE place:
    ``backend/environments/manifest.py``'s ``BUILTIN_TOOL_SPECS``."""

    SESSION_START = "session_start"
    SESSION_END = "session_end"
    EXEC = "exec"
    READ_FILE = "read_file"
    WRITE_FILE = "write_file"
    # Copy one of the conversation's
    # attachments (an `<attachment:N>` token) into /work/in.
    IMPORT_ATTACHMENT = "import_attachment"


class McpAuthType(StrEnum):
    """``mcp_servers.auth_type`` (migration 0110).

    How CollHive authenticates its outbound calls to the server. ``NONE``:
    no credentials are sent. ``STATIC_API_KEY``: a static credential is
    sent, shaped by ``credential_scope``/``credential_scheme``/
    ``credential_header`` (``McpCredentialScope``/``McpCredentialScheme``
    below). ``OAUTH``: each employee's own OAuth 2.0 (authorization code)
    access token from ``oauth_tokens`` is sent — identity proxying, never a
    shared account. The column is nullable and NULL means the same as
    ``NONE``; the CHECK constrains only non-NULL values.
    """

    NONE = "none"
    STATIC_API_KEY = "static_api_key"
    OAUTH = "oauth"


class McpCredentialScope(StrEnum):
    """``mcp_servers.credential_scope`` (migration 0102).

    ``SHARED`` (default) is the pre-existing behaviour: one tenant-wide
    ``static_api_key`` on the server row, used for every call regardless of
    which employee made it. ``PER_USER`` is new: each employee stores their
    own credential once, in the existing per-(user, server) ``oauth_tokens``
    table (``access_token`` = the credential, no refresh token, no expiry)
    — reuses OAuth's injection/encryption/key-rotation machinery rather
    than adding a second credential store.
    """

    SHARED = "shared"
    PER_USER = "per_user"


class McpCredentialScheme(StrEnum):
    """``mcp_servers.credential_scheme`` (migration 0102).

    How a static credential is turned into an HTTP header —
    ``backend.mcp_client.client.build_static_auth_header`` is the one place that
    maps a ``(scheme, header_name, credential)`` triple to the header dict.
    ``BEARER`` (default): ``Authorization: Bearer <credential>``. ``BASIC``:
    ``Authorization: Basic base64(<credential>)`` — the stored credential is
    ``user:password``; CollHive encodes it, the admin never pastes base64.
    ``HEADER``: ``<credential_header>: <credential>`` verbatim, under
    whatever header name ``mcp_servers.credential_header`` names.
    """

    BEARER = "bearer"
    BASIC = "basic"
    HEADER = "header"


class McpOauthClientAuthMethod(StrEnum):
    """``mcp_servers.oauth_token_endpoint_auth_method`` (migration 0126).

    How CollHive authenticates itself at an OAuth server's token endpoint (the
    code exchange and every refresh) — the RFC 7591 / RFC 8414 names.
    ``CLIENT_SECRET_POST`` (default, the only behaviour):
    ``client_id`` + ``client_secret`` in the form body. ``CLIENT_SECRET_BASIC``:
    HTTP Basic with the URL-encoded pair (RFC 6749 §2.3.1). ``NONE``: a public
    client — ``client_id`` only, no secret, and only ever with PKCE S256.
    ``backend.oauth.protocol.token_client_auth`` is the one place that maps a
    method to the request.
    """

    CLIENT_SECRET_POST = "client_secret_post"
    CLIENT_SECRET_BASIC = "client_secret_basic"
    NONE = "none"


class McpOauthDiscoveredField(StrEnum):
    """Elements of ``mcp_servers.oauth_discovered_fields`` (migration 0126).

    Which OAuth settings OAuth discovery (or dynamic client registration, for
    ``CLIENT_ID``) supplied rather than the admin. Re-discover refreshes these
    and never touches the others; a value the admin types replaces the
    discovered one and drops it from the list.
    """

    AUTHORIZE_URL = "authorize_url"
    TOKEN_URL = "token_url"
    SCOPES = "scopes"
    CLIENT_ID = "client_id"


# Default value of mcp_servers.credential_header (migration 0102) — the
# conventional header name for BEARER/BASIC; a HEADER-scheme server always
# overrides it with its own header name.
DEFAULT_MCP_CREDENTIAL_HEADER = "Authorization"


class WrapperTransport(StrEnum):
    HTTP = "http"
    CLI_SUBPROCESS = "cli_subprocess"


class OauthEventType(StrEnum):
    CONSENT_INITIAL = "consent_initial"
    CONSENT_RENEWAL = "consent_renewal"
    CONSENT_SCOPE_EXPANSION = "consent_scope_expansion"
    CONSENT_DECLINED = "consent_declined"
    TOKEN_DISCONNECTED = "token_disconnected"
    TOKEN_REFRESH_FAILED = "token_refresh_failed"
    OAUTH_MISSING_SCOPE_OBSERVED = "oauth_missing_scope_observed"
    # A consent result claimed by someone other than the user who
    # started the consent — refused, the result discarded.
    CONSENT_CLAIM_REFUSED = "consent_claim_refused"


class UpdateChannel(StrEnum):
    STABLE = "stable"
    BETA = "beta"


class ThinkingLevel(StrEnum):
    OFF = "off"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"


class RetryWaitStrategy(StrEnum):
    """``llm_models.retry_wait_strategy`` (migration 0131) — how a
    model waits between retries of a temporary failure when no provider
    Retry-After is honoured: ``exponential_jitter`` (full jitter, the default)
    or ``fixed`` (``llm_models.retry_fixed_wait_seconds``)."""

    EXPONENTIAL_JITTER = "exponential_jitter"
    FIXED = "fixed"


class ProviderKind(StrEnum):
    """``llm_providers.kind`` — which pydantic-ai provider class
    (and so which chat model class, default Base URL, auth header and
    model-name namespace) a provider's models are built with. The mapping
    table is ``backend.providers.registry.PROVIDER_KINDS``; migration 0113
    freezes these 26 values in ``ck_llm_providers_kind``."""

    ANTHROPIC = "anthropic"
    GOOGLE = "google"
    OPENAI = "openai"
    OPENROUTER = "openrouter"
    DEEPSEEK = "deepseek"
    TOGETHER = "together"
    FIREWORKS = "fireworks"
    CEREBRAS = "cerebras"
    SAMBANOVA = "sambanova"
    NEBIUS = "nebius"
    MOONSHOTAI = "moonshotai"
    ALIBABA = "alibaba"
    ZAI = "zai"
    CRUSOE = "crusoe"
    OVHCLOUD = "ovhcloud"
    HEROKU = "heroku"
    VERCEL = "vercel"
    LITELLM = "litellm"
    OPENAI_COMPATIBLE = "openai_compatible"
    OLLAMA = "ollama"
    VLLM = "vllm"
    GROQ = "groq"
    MISTRAL = "mistral"
    COHERE = "cohere"
    HUGGINGFACE = "huggingface"
    XAI = "xai"


class ThinkingBudgetSupport(StrEnum):
    """Whether a provider kind takes a thinking budget in tokens,
    as ``GET /api/admin/providers/kinds`` lists it: ``always`` (every model of
    the kind), ``per_model`` (depends on the model: Anthropic's adaptive models
    take a level only) or ``never`` (the kind takes a thinking level only).
    The rule is ``backend.providers.thinking_budget``; not a stored column."""

    ALWAYS = "always"
    PER_MODEL = "per_model"
    NEVER = "never"


class SystemModelSetting(StrEnum):
    """``system_model_entries.setting`` (migration
    0124; renamed from ``system_backup_entries``, migration 0166) —
    which ``system_config`` model setting a model list belongs to. Migration
    0124 freezes these four in ``ck_system_model_entries_setting``."""

    SUPERVISOR = "supervisor"
    ADMIN_AGENT = "admin_agent"
    TITLE_GENERATOR = "title_generator"
    GUARD = "guard"
    SUMMARY = "summary"
    # Migration 0223: the "Prompt improvement" list; empty = the feature is off everywhere.
    PROMPT_IMPROVEMENT = "prompt_improvement"


class Modality(StrEnum):
    IMAGE = "image"
    DOCUMENT = "document"
    AUDIO = "audio"
    VIDEO = "video"


class TraceActor(StrEnum):
    """Known ``audit_trace_events.actor`` values — a code-level convenience, NOT a
    DB constraint (the column is intentionally free text; other values such as
    ``identity`` are also written, and llm.py passes ``actor`` through freely).

    supervisor   — the Supervisor LLM agent
    subagent     — a PersonaSubagent (the per-skill tool loop)
    admin_agent  — the Admin MCP Assistant agent
    identity     — the Identity Proxying step
    automation   — the Automations scheduler/runner
    title_generator — the conversation title's model call (its retries send
                   no `recovery` frame)
    summariser   — the rolling summary's model call
    answer_checker — the Answer check's model call
    prompt_improver — the "Improve my prompt" model call
    """

    SUPERVISOR = "supervisor"
    SUBAGENT = "subagent"
    ADMIN_AGENT = "admin_agent"
    IDENTITY = "identity"
    AUTOMATION = "automation"
    TITLE_GENERATOR = "title_generator"
    SUMMARISER = "summariser"
    ANSWER_CHECKER = "answer_checker"
    PROMPT_IMPROVER = "prompt_improver"


class AutomationBlockKind(StrEnum):
    """Discriminator for ``automation_blocks.kind``.

    ``DELIVERY`` (migration 0069) promotes delivery from a
    shoehorned ``action`` subtype to a first-class kind — the pipeline is
    four stages: trigger -> condition -> action -> delivery. See
    ``AUTOMATION_BLOCK_VALID_SUBTYPES`` for what each kind may carry.

    ``FOR_EACH`` (migration 0076) adds a fifth, structural
    kind: a loop primitive whose block carries only a default item cap +
    hard safety ceiling (``config``/``caps``) — the user binds the list to
    iterate + per-run cap in the STEP's ``params`` at compose time. Per
    the maintainer's locked decision, ``for_each`` stays an
    admin-authored block (uniform node model — every ``automation_steps``
    row has a non-NULL ``block_id``, including control-flow nodes) rather
    than a built-in composer primitive with no block row.
    """

    TRIGGER = "trigger"
    CONDITION = "condition"
    ACTION = "action"
    DELIVERY = "delivery"
    FOR_EACH = "for_each"


class AutomationBlockSubtype(StrEnum):
    """Concrete ``automation_blocks.subtype`` values.

    A validated CLOSED SET, kept kind-aware via
    ``AUTOMATION_BLOCK_VALID_SUBTYPES`` below and enforced at the DB layer by
    the ``ck_automation_blocks_kind_subtype`` CHECK (migration 0065). Before
    0065, ``subtype`` was free text validated only "not empty" — a run that
    hit an unhandled subtype silently no-op'd (backend/automations/runner.py).

    New members are added here — and to the mapping, and to a migration
    extending the CHECK — only once the subtype is actually built. This is
    deliberately NOT an aspirational list: planned-but-not-built subtypes
    (e.g. condition predicates such as value_gt / regex_match) do not belong here until they ship.

    ``WEBHOOK`` (migration 0066, authoring slice) is the
    ADMIN-AUTHORING half only: a block declares the auth METHOD
    (``WebhookAuthType``: token|hmac) in its ``config`` JSONB. No inbound
    endpoint, per-automation secret minting, signature verification, or
    rate limiting exists yet — those are the runtime slice.

    ``DELIVERY`` (retained, no longer used in any valid pair — migration
    0069): this member is kept, not deleted, purely so the
    old ``(action, delivery)`` pair stays expressible for the migration's
    downgrade path (and any code/tests that need to name the earlier
    shape). The live pairing is now ``(delivery, chat)`` via ``CHAT``
    below — do not add ``DELIVERY`` back to any kind's valid set.
    ``CHAT`` is the delivery method that posts the ai_step result as a
    chat message to the automation's owner (sign-off:
    delivery subtypes are ``{chat, webhook}``).

    ``WEBHOOK`` is REUSED across two kinds (migration 0072) — the "bidirectional connector": on
    ``kind=trigger`` it is the INBOUND method (an external caller fires the
    automation, see above); on ``kind=delivery`` it is the OUTBOUND method
    (CollHive POSTs the ai_step result to a user-supplied URL, HMAC/token
    signed — see ``backend/automations/delivery_webhook.py`` and
    ``AutomationDeliveryWebhook``). Same auth vocabulary
    (``WebhookAuthType``: token|hmac), opposite direction, separate storage
    tables (``automation_trigger_webhooks`` vs
    ``automation_delivery_webhooks`` — see that model's docstring for why
    they are not unified).

    ``EXPRESSION`` (migration 0076) is the ONLY
    ``condition`` subtype — a single generic predicate
    (``{left_ref, operator, right, outcomes[]}`` in ``params``/
    ``parameter_schema``; the operator vocabulary is an app-layer allowlist,
    not a DB CHECK). Per the locked decision, discrete predicate
    subtypes (``value_gt``, ``regex_match``, …) were rejected in favor of
    one generic block — a NEW condition variant is admin authoring (a new
    ``automation_blocks`` row), not a migration; only a brand-new operator
    *primitive* the engine lacks would need (non-migration) engine code.

    ``FOR_EACH`` (migration 0076) is the ONLY ``for_each``
    subtype — the loop primitive block. See ``AutomationBlockKind.FOR_EACH``.
    """

    SCHEDULED = "scheduled"
    WEBHOOK = "webhook"
    AI_STEP = "ai_step"
    DELIVERY = "delivery"
    CHAT = "chat"
    EXPRESSION = "expression"
    FOR_EACH = "for_each"


class WebhookAuthType(StrEnum):
    """Auth method declared on a ``trigger/webhook`` automation block.

    Block-level config only — the METHOD, not a secret (the per-automation
    secret is minted in the runtime slice). Reused
    by that runtime slice, so it lives here rather than being re-declared.

    token — the caller presents a per-automation secret token (verification
            mechanics: runtime slice).
    hmac  — the caller signs the raw request body; the block additionally
            declares ``signature_header`` (required) and an optional
            ``provider`` label (e.g. "github").
    """

    TOKEN = "token"
    HMAC = "hmac"


# Single source of truth for which (kind, subtype) pairs are valid — consumed
# by the block-write validators (backend/schemas/automations.py, called from
# backend/services/automation_blocks.py) and the block seed
# (backend/db/seed.py). The DB CHECK (ck_automation_blocks_kind_subtype,
# migration 0065, re-scoped by migration 0069) and the ORM model's matching
# CheckConstraint are hand-written to mirror this mapping (kept separate so
# the CHECK's SQL text stays a fixed, reviewable literal rather than being
# generated from a set with unstable iteration order).
AUTOMATION_BLOCK_VALID_SUBTYPES: dict[AutomationBlockKind, frozenset[AutomationBlockSubtype]] = {
    AutomationBlockKind.TRIGGER: frozenset(
        {AutomationBlockSubtype.SCHEDULED, AutomationBlockSubtype.WEBHOOK}
    ),
    # 'delivery' moved OUT of action's valid subtypes in migration 0069 — it is now its own kind
    # (below). ai_step is the only
    # action subtype.
    AutomationBlockKind.ACTION: frozenset({AutomationBlockSubtype.AI_STEP}),
    # A single generic predicate subtype (migration 0076) —
    # was an intentional, documented placeholder
    # before that. See AutomationBlockSubtype.EXPRESSION for the shape.
    AutomationBlockKind.CONDITION: frozenset({AutomationBlockSubtype.EXPRESSION}),
    # Promoted from a shoehorned action/delivery pair (migration 0069) — delivery is a first-class
    # pipeline stage, not an action
    # flavor. 'chat' posts the result as a chat message to the owner
    # (existing behavior, re-tagged by the 0069 migration's data pass);
    # 'webhook' (outbound, migration 0072) POSTs the
    # result to a user-supplied URL, signed — see
    # backend/automations/delivery_webhook.py + AutomationDeliveryWebhook.
    AutomationBlockKind.DELIVERY: frozenset(
        {AutomationBlockSubtype.CHAT, AutomationBlockSubtype.WEBHOOK}
    ),
    # The loop primitive (migration 0076) — see
    # AutomationBlockKind.FOR_EACH.
    AutomationBlockKind.FOR_EACH: frozenset({AutomationBlockSubtype.FOR_EACH}),
}


class AutomationStatus(StrEnum):
    """Lifecycle state of a user-owned automation row."""

    ACTIVE = "active"
    PAUSED_RECONSENT = "paused_reconsent"
    ERROR = "error"
    DISABLED = "disabled"


class StepRole(StrEnum):
    """Role of a step within an automation (mirrors block kind vocabulary).

    ``DELIVERY`` (migration 0069) replaces the old
    role=action-for-a-delivery-block smell: a delivery step's role now
    matches its block's kind symmetrically, same as trigger/condition/action.

    ``FOR_EACH`` (migration 0076) mirrors
    ``AutomationBlockKind.FOR_EACH`` — a loop step's role.
    """

    TRIGGER = "trigger"
    CONDITION = "condition"
    ACTION = "action"
    DELIVERY = "delivery"
    FOR_EACH = "for_each"


class PathWhen(StrEnum):
    """Which boolean branch an ``automation_paths`` row represents (migration 0080).

    Pins the true/false -> outcome_key mapping explicitly, replacing a
    positional convention (``paths[0]``=true / ``paths[1]``=false, ordered by
    ``created_at``/``id``) that silently inverted a condition whenever the
    composer's path-lifecycle UI deleted and recreated an outcome — no UI
    reordering needed. ``ck_automation_paths_when``
    + ``uq_automation_paths_condition_step_when`` (at most one ``true`` and
    one ``false`` row per condition step) enforce this at the DB layer.
    Consumed by ``backend.automations.graph_runner._select_outcome_key``.
    """

    TRUE = "true"
    FALSE = "false"


class AutomationTrigger(StrEnum):
    """How an automation run was started (``audit_tool_calls.automation_trigger``).

    NULL on the column for any turn not initiated by an automation (i.e. when
    ``automation_id`` is also NULL). Non-NULL rows are always one of:

    scheduled — the scheduler (backend/automations/scheduler.py) claimed the
                automation because ``next_run_at`` was due.
    manual    — a user clicked "Run now" (``POST /api/automations/{id}/run``); ``next_run_at`` is
    left
                untouched by this trigger.
    webhook   — an authenticated inbound HTTP call to
                ``POST /api/automations/webhooks/{webhook_id}`` (token auth). Like ``manual``,
                ``next_run_at``
                is left untouched — a webhook automation has no schedule
                (``next_run_at`` is NULL from creation, see
                ``backend.db.models.automations.AutomationTriggerWebhook``).

    Reused verbatim (migration ``0090``) for
    ``automation_runs.trigger`` — the same three-value vocabulary describes
    how a *run* started, one level down from ``audit_tool_calls``' turn-level
    column. Not renamed/extended for that reuse: a run's trigger is exactly
    one of these three, no new value needed.
    """

    SCHEDULED = "scheduled"
    MANUAL = "manual"
    WEBHOOK = "webhook"


class AutomationRunStatus(StrEnum):
    """Terminal (or in-flight) state of one ``automation_runs`` row (migration ``0090``).

    This is a NEW, per-*run* vocabulary — deliberately not a reuse of
    ``AuditStatus`` (the per ai_step-dispatch status written to
    ``audit_tool_calls.status`` by ``runner.py::_execute_ai_step``) or of
    ``AutomationStatus`` (the coarse 4-value lifecycle on the automation/
    instance row itself: active/paused_reconsent/error/disabled). Neither
    existing set maps 1:1 onto what ONE RUN of the graph executor
    (``backend/automations/graph_runner.py::run_graph``) can actually end
    with — ``AuditStatus`` is per-call, not per-run, and lacks a value for
    "still running" or for the ceiling/undeclared-tool branches that leave
    the automation ACTIVE but still end that one run early;
    ``AutomationStatus`` collapses nine of ``run_graph``'s eleven except-
    branches into a single ``error``, which is exactly the granularity the
    "one dated thread per run" / the automation instance view's per-run status
    needs to recover.

    Checked against ``run_graph``'s live except-clauses (2026-09-03) and
    matched as follows — see that function's module docstring / the
    "Automations" ARCHITECTURE section for the exception classes:

      running           — the row is inserted at run start, before the
                           graph executes (written by the runner; no
                           writer).
      success            — the graph completed (``executed >= 0`` with no
                           exception reaching the top-level try/except).
      paused_reconsent   — ``OAuthConsentRequired``.
      policy_blocked     — ``_UnattendedRunNeedsAttention(reason=
                           "policy_blocked")``.
      clarification      — ``_UnattendedRunNeedsAttention(reason=
                           "clarification")`` (permanently unreachable for
                           an ai_step today — kept
                           because ``_UnattendedRunNeedsAttention`` is
                           generic over both reasons; costs nothing to
                           carry).
      autonomy_denied    — ``AutonomyCeilingError`` (a "soft" branch: the
                           AUTOMATION stays ``active``, but this particular
                           RUN still ended without completing every
                           reachable step).
      rbac_denied        — ``RBACDeniedError``.
      error              — every other except-branch: ``SkillUnavailableError``,
                           ``UndeclaredToolError``, ``AutomationGraphUnsupportedError``,
                           ``AutomationLoopListRefError``,
                           ``AutomationLoopAllIterationsFailedError``,
                           ``LLMTransientError``, and the generic
                           ``except Exception`` catch-all. Folded into one
                           value rather than given eight of its own:
                           ``SkillUnavailableError`` is the only one of
                           these with any real distinguishing signal
                           (``AuditStatus.SKILL_UNAVAILABLE`` exists at the
                           per-call level for exactly that reason), and a
                           future slice can split it out of ``error`` here
                           if the per-run history view ever needs to tell
                           it apart from a generic failure — this
                           vocabulary favours staying close to what the
                           own spec asked for over exhaustively
                           mirroring every graph_runner exception branch.

    No CHECK ties this to ``AutomationStatus`` or ``AuditStatus`` — the
    three vocabularies are allowed to diverge; this one describes the RUN,
    not the automation/instance's ongoing lifecycle or a single tool call.
    """

    RUNNING = "running"
    SUCCESS = "success"
    ERROR = "error"
    RBAC_DENIED = "rbac_denied"
    POLICY_BLOCKED = "policy_blocked"
    AUTONOMY_DENIED = "autonomy_denied"
    CLARIFICATION = "clarification"
    PAUSED_RECONSENT = "paused_reconsent"


class MaxAutonomy(StrEnum):
    """Highest autonomy level an action block is permitted to exercise.

    NULL on non-action blocks (trigger / condition).
    read_only — block may only dispatch skills whose declared tool row has
    ``skill_tools.mutating = false`` (moved off
    ``skills.mutating``).
    unrestricted — no automation ceiling at all: the generic
    personal-skill block only (a DB CHECK pins it to that id). A personal
    skill's step follows chat's write rules, narrowed only by the owner's
    security profile and the per-call gate.
    """

    READ_ONLY = "read_only"
    UNRESTRICTED = "unrestricted"


class AiStepSource(StrEnum):
    """Where an ``action/ai_step`` block's behaviour comes from.

    NULL on non-ai_step blocks (mirrors ``MaxAutonomy`` — meaningful only
    for ``kind=action, subtype=ai_step``; enforced at the app layer, not by
    a DB-level kind/subtype CHECK — see migration 0084's docstring for why
    that mirrors ``max_autonomy``'s own treatment rather than adding a new
    kind-scoped CHECK).

    library_skill — dispatches exactly one named library skill
        (``automation_blocks.source_skill_id``), with the model choosing
        among that skill's own declared tools. Tool access flows ONLY
        through skills — this is the sole way an ai_step may call a tool.
    free_prompt — a pure model step (summarise, draft, decide) over the
        context envelope, with NO tools at all. Replaces the legacy
        behaviour where every ai_step ran a free prompt WITH full routing
        and tool access via ``Supervisor.run`` — that combination no longer
        exists; a free prompt is now always tool-less.
    personal_skill — the ONE generic system block (``PERSONAL_SKILL_BLOCK_ID``)
        a step of an employee's own automation uses to run one of their
        personal skills: the skill is named by the STEP
        (``automation_steps.personal_skill_id``), never by a per-skill block,
        so no personal row exists on the admin side. Dispatched like a
        library skill, as the automation's own persona.
    """

    LIBRARY_SKILL = "library_skill"
    FREE_PROMPT = "free_prompt"
    PERSONAL_SKILL = "personal_skill"


# The fixed id of the generic system block every personal-skill step points
# at. Created on first use (get-or-create, ON CONFLICT DO
# NOTHING — ``backend.services._own_automation_steps``), hidden from every
# block list and refused on every admin write.
PERSONAL_SKILL_BLOCK_ID = uuid.UUID("00000000-0000-4000-8000-0000000858a1")


class ConversationMode(StrEnum):
    """How a ``delivery/chat`` automation block resolves its delivery conversation
    (decoupling the always-on monitoring thread,
    ``automations.conversation_id``, from the user-facing delivery
    conversation the result is actually posted to).

    Read from the delivery block's ``config`` JSONB (``conversation_mode``
    key), NOT a dedicated DB column/CHECK — validated
    (``backend/schemas/automations.py::validate_chat_delivery_config``,
    called from ``backend/services/automation_blocks.py``) on write, and
    treated as absent-means-``PER_RUN`` by the runner on read
    (fail-safe for the pre-existing seeded "Chat Delivery" block, whose
    config is ``{}``).

    per_run — a NEW conversation is created for every delivery (the
              legacy default/only behavior... except the result now ALSO
              always lands in monitoring, see the runner module docstring).
    single  — the automation's ``delivery_conversation_id`` is created once
              and reused on every subsequent delivery.
    """

    PER_RUN = "per_run"
    SINGLE = "single"


class AdminChatFileDirection(StrEnum):
    """``admin_chat_files.direction`` (migration 0183): ``upload`` is a file the
    admin attached to a prompt; ``download`` is one a tool produced for them (an export, a file a
    Try it sent)."""

    UPLOAD = "upload"
    DOWNLOAD = "download"


class AttachmentOrigin(StrEnum):
    """``message_attachments.origin`` (migration 0138): where
    the file came from. ``upload`` — sent by the employee, or an image a tool
    returned (every row before the migration). ``sandbox_output`` — a file the
    turn's tools delivered with a reply or a run's output: an execution
    environment's session, or the built-in ``download_file`` tool (which
    reuses the value on purpose). Decides how a conversation
    read lists it: an upload is inlined as before, a sandbox output (and a
    sandbox-only upload) is listed by metadata and fetched through the
    download route."""

    UPLOAD = "upload"
    SANDBOX_OUTPUT = "sandbox_output"


class StorageBackend(StrEnum):
    """``message_attachments.storage_backend`` — which ``BlobStore`` backend
    holds THIS row's ciphertext.

    Read at DUAL-READ time by the row itself (``backend/services/
    conversations.py``), never from the process-wide ``BLOB_STORE`` setting
    — a fleet with rows written under different backends over time (e.g.
    after a past ``BLOB_STORE`` change from ``postgres`` to ``filesystem``)
    must read each row correctly regardless of what the CURRENT process is
    configured for. The full three-way set was carved out in the
    CHECK constraint (migration 0101) and here, even though only
    ``postgres`` had a real ``BlobStore`` implementation at that point (see
    ``backend/storage/__init__.py::get_blob_store``) — the filesystem store adds
    ``FilesystemBlobStore`` (now the default write backend); ``s3`` (a
    future S3 backend) needs no new migration to add its own enum value.

    postgres   — bytes live in this row's own ``data`` BYTEA column
                 (encrypted; see ``backend/services/_conversations_crypto.py``).
                 No longer written by any code ("transition
                 dropped" ) — every row with this value
                 predates this release, and stays readable indefinitely via
                 ``PostgresBlobStore`` (dual-read; `get_blob_store_for_backend`
                 keeps a working instance for it even though `BLOB_STORE`
                 itself may no longer be set to `postgres`).
    filesystem — bytes live under ``object_key`` on the local filesystem
                 (the default write backend as of this release; see
                 ``backend/storage/filesystem.py``).
    s3         — bytes live under ``object_key`` in an S3-compatible object
                 store (a future backend — not yet implemented).
    """

    POSTGRES = "postgres"
    FILESYSTEM = "filesystem"
    S3 = "s3"


# The jsonpath filters of ``argv_template_check_sql``. Each is called with
# ``silent => true`` so a non-array value fails the CHECK instead of raising.
_ARGV_PATH_FOREIGN_ITEM = 'strict $[*] ? (@.type() != "string" && @.type() != "object")'
_ARGV_PATH_TOKENS = 'strict $[*] ? (@.type() == "string")'
_ARGV_PATH_GROUP_TOKENS = (
    'strict $[*] ? (@.type() == "object" && exists(@.tokens) '
    '&& @.tokens.type() == "array").tokens[*]'
)


def argv_template_check_sql(max_tokens: int) -> str:
    """``ck_environment_tools_argv_template`` (migration
    0134): ``argv_template`` is a JSONB array of tokens (strings) and groups
    (objects), its first item a string, holding 1..*max_tokens* tokens
    counting every group's ``tokens``. The backstop of
    ``backend/environments/validation.py``, which checks each group's shape."""

    def count(path: str) -> str:
        return f"jsonb_array_length(jsonb_path_query_array(argv_template, '{path}', '{{}}', true))"

    return (
        "jsonb_typeof(argv_template) = 'array' "
        "AND jsonb_typeof(argv_template -> 0) = 'string' "
        f"AND NOT jsonb_path_exists(argv_template, '{_ARGV_PATH_FOREIGN_ITEM}', '{{}}', true) "
        f"AND {count(_ARGV_PATH_TOKENS)} + {count(_ARGV_PATH_GROUP_TOKENS)} "
        f"BETWEEN 1 AND {max_tokens}"
    )


def sql_in(column: str, enum_cls) -> str:
    """Build a SQL IN check expression for a CHECK constraint from a StrEnum."""
    values = ", ".join(f"'{v}'" for v in enum_cls)
    return f"{column} IN ({values})"
