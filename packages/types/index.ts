// Re-export all generated types (Pydantic → OpenAPI → TypeScript).
// Do not edit files under generated/ — they are overwritten by `turbo run codegen`.
export * from "./generated/types.gen";

import type {
  McpAuthType,
  ModelListChainEntry,
  ModelListModelEntry,
  PersonaConsultedPayload,
  RoutedPayload,
} from "./generated/types.gen";

// ---------------------------------------------------------------------------
// ModelListEntry — one entry of a model setting's list
// ---------------------------------------------------------------------------
// The backend's `ModelListEntry` (backend/schemas/model_settings.py) is a plain
// union, which codegen inlines at every use; this names it once. Narrow with
// `"model_id" in entry`.
export type ModelListEntry = ModelListModelEntry | ModelListChainEntry;

// ---------------------------------------------------------------------------
// AgentAction — discriminated union
// ---------------------------------------------------------------------------
// The canonical AgentAction union and all its member types (NavigateTo,
// HighlightElement, OpenDrawer, PrefillField, FocusElement) are generated
// from the Pydantic models in backend/admin_agent/actions.py and re-exported
// above.
//
// TypeScript narrows these via the `action_type` literal on each member.
// Save / delete / confirm types are deliberately absent — the union is the
// enforcement surface at both the Python and TypeScript layers.

// ---------------------------------------------------------------------------
// Provider delete types — pending codegen propagation
// ---------------------------------------------------------------------------
// These mirror the Pydantic models ProviderAssignment / ProviderDeleteBlockers
// in backend/api/admin/providers.py. Remove once codegen runs and they appear
// in generated/types.gen.ts.

export type ProviderAssignment = {
  id: string;
  name: string;
  /** The chain the owner's model list holds the model through. */
  via_chain?: string | null;
};

export type ProviderDeleteBlockers = {
  audit_history: boolean;
  system_assignments: Array<string>;
  persona_assignments: Array<ProviderAssignment>;
  skill_assignments: Array<ProviderAssignment>;
};

export type HealthResponse = {
  status: "ok" | "degraded";
  checks: Record<string, "ok" | "down">;
};

export type ModelAssignment = {
  id: string;
  name: string;
  /** The chain the owner's model list holds the model through. */
  via_chain?: string | null;
};

export type ModelDeleteBlockers = {
  audit_history: boolean;
  system_assignments: Array<string>;
  persona_assignments: Array<ModelAssignment>;
  skill_assignments: Array<ModelAssignment>;
};

// ---------------------------------------------------------------------------
// Electron local state types — not part of the API schema, hand-authored here
// ---------------------------------------------------------------------------

/** Persisted workspace connection, stored via Electron safeStorage. */
export type WorkspaceConfig = {
  /** Base URL of the CollHive backend (e.g. "https://collhive.acme.com"). */
  url: string;
};

/** Status of the user's OAuth token in the OS keychain. */
export type KeychainTokenStatus = "present" | "absent" | "expired";

/** Full Electron-side local state, composed from safeStorage + OS keychain. */
export type ElectronLocalState = {
  /** Null until the user completes the first-launch workspace URL flow. */
  workspace: WorkspaceConfig | null;
  /** Reflects whether a valid token exists in the OS keychain. */
  tokenStatus: KeychainTokenStatus;
};

// ---------------------------------------------------------------------------
// OAuth consent — WebSocket frame + Electron local state
// ---------------------------------------------------------------------------

// `NeedsConsentFrame` (and `NeedsCredentialFrame`) are generated from
// `backend/api/schemas/chat.py` and re-exported via
// `export * from "./generated/types.gen"` — the hand-typed copy that lived
// here was retired (a local export would shadow the generated one).

/** Persisted per-device record of servers the user has declined to authorize. */
export type DeclinedConsents = {
  [serverId: string]: { declined_at: string; server_name: string };
};

// ---------------------------------------------------------------------------
// OAuth audit events — admin API response
// ---------------------------------------------------------------------------
// `OauthEventResponse` is generated (backend/schemas/audit.py) and re-exported
// via `export * from "./generated/types.gen"` above — this file used to carry
// a hand-duplicated copy that had drifted into exact parity with the
// generated shape (a local export silently shadows a star-reexport of the
// same name, so the duplicate was live, not dead code). Removed rather than
// kept in sync a third time when the generated shape changed
// (`mcp_server_id` nullable, new `mcp_server_name` field) — one definition,
// the generated one, per CLAUDE.md's codegen convention.

// ---------------------------------------------------------------------------
// API Wrappers
// ---------------------------------------------------------------------------

export type OperationParameter = {
  name: string;
  param_in: "path" | "query" | "header" | "body";
  type: "string" | "integer" | "number" | "boolean" | "object" | "array";
  description: string;
  required: boolean;
  // CLI-specific argv mapping
  flag?: string;
  argv_when_true?: string[];
  argv_when_false?: string[];
};

export type WrapperOperation = {
  name: string;
  description: string;
  // HTTP transport
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  path?: string;
  // CLI transport
  subcommand?: string;
  args_template?: string;
  timeout_s?: number;
  parameters: OperationParameter[];
  response_shape: Record<string, unknown> | null;
  enabled: boolean;
  // Frontend-only: set by AI assistant, stripped before saving to backend
  _ai_generated?: boolean;
};

export type WrapperLatestTestResult = {
  status: "success" | "failed";
  tested_at: string;
  latency_ms: number | null;
  is_stale: boolean;
  error_message?: string | null;
};

export type WrapperTestSummary = {
  total_operations: number;
  green: number;
  red: number;
  stale: number;
  untested: number;
};

export type WrapperTestRunResponse = {
  status: "success" | "failed";
  latency_ms: number;
  response_preview: string | null;
  truncated: boolean;
  error_message: string | null;
  tested_at: string;
};

export type WrapperResponse = {
  id: string;
  mcp_server_id: string;
  display_name: string;
  transport: "http" | "cli_subprocess";
  base_config: Record<string, unknown>;
  token_injection: Record<string, unknown>;
  auth_type: string | null;
  // `auth_type` "static_api_key" only: whose key is sent. The shared key is write-only —
  // `has_static_api_key` says only whether one is stored; `needs_key` marks a shared-key
  // wrapper with none (its calls are refused until an admin sets it).
  credential_scope?: "shared" | "per_user";
  has_static_api_key?: boolean;
  needs_key?: boolean;
  // Key auth whose token injection has no place for the key (saved before key auth existed).
  key_no_place?: boolean;
  cli_extra_env?: Record<string, string>;
  operations: WrapperOperation[];
  enabled: boolean;
  created_at: string;
  updated_at: string;
  // Populated on GET /{id}; null on list.
  latest_test_results?: Record<string, WrapperLatestTestResult> | null;
  // Populated on list; null on GET /{id}.
  test_summary?: WrapperTestSummary | null;
};

export type WrapperCreate = {
  display_name: string;
  transport: "http" | "cli_subprocess";
  base_config: Record<string, unknown>;
  token_injection: Record<string, unknown>;
  auth_type?: McpAuthType | null;
  credential_scope?: "shared" | "per_user";
  static_api_key?: string | null;
  cli_extra_env?: Record<string, string>;
  operations?: WrapperOperation[];
  enabled?: boolean;
};

export type WrapperPatch = {
  display_name?: string;
  transport?: "http" | "cli_subprocess";
  base_config?: Record<string, unknown>;
  token_injection?: Record<string, unknown>;
  auth_type?: McpAuthType | null;
  credential_scope?: "shared" | "per_user" | null;
  static_api_key?: string | null;
  cli_extra_env?: Record<string, string>;
  operations?: WrapperOperation[];
  enabled?: boolean;
};

export type OpenApiImportResult = {
  base_url: string;
  operations: WrapperOperation[];
};

export type RefreshSpecDiff = {
  added: WrapperOperation[];
  removed: WrapperOperation[];
  changed: { name: string; old: WrapperOperation; new: WrapperOperation }[];
};

export type WrapperDiscoverRequest = {
  transport: "http" | "cli_subprocess";
  source_type: "url" | "cli_help";
  url?: string;
  cli_help_output?: string;
  follow_links?: boolean;
};

export type WrapperDiscoverResult = {
  operations: WrapperOperation[];
  notes: string[];
};

// ---------------------------------------------------------------------------
// Chat — conversation_created server frame (not yet in codegen output)
// ---------------------------------------------------------------------------

export type ConversationCreatedFrame = {
  type: "conversation_created";
  conversation_id: string;
};

// ---------------------------------------------------------------------------
// Chat — consult server frame
// ---------------------------------------------------------------------------
// A dedicated WS frame for a `persona_consulted` trace event, sent
// regardless of detailed-view mode (`backend/api/chat.py::_send_trace_frame`
// — the consult handoff divider is a normal-view element; the ordinary
// `trace_event` frame carrying the same event stays detailed-view-gated).
// Its fields are exactly `PersonaConsultedPayload`'s keys — the target
// persona's name plus opaque ids, never a skill name, which the
// redaction rule permits streaming unconditionally. Not (yet) in codegen output — the payload shape is
// generated (`PersonaConsultedPayload`, reused here), but the WS envelope
// itself has no backing Pydantic response model.

export type ConsultFrame = { type: "consult" } & PersonaConsultedPayload;

// ---------------------------------------------------------------------------
// Chat — routed server frame
// ---------------------------------------------------------------------------
// A dedicated WS frame for a `group_routed` trace event, sent regardless of
// detailed-view mode — the persona PILL is a normal-view element, same
// reasoning as `ConsultFrame` above (without this, a `locked_off`
// deployment showed the handoff divider with no indication of who the
// answering persona actually was). Its fields are `RoutedPayload`'s keys
// minus `skill_id` — the answering persona's display fields only; an
// invoked skill's id stays on the detailed-view-gated trace row (the earlier group fields are gone).
// Not (yet) in codegen output — the payload shape is generated
// (`RoutedPayload`, reused here), but the WS envelope itself has no backing
// Pydantic response model.

export type RoutedFrame = { type: "routed" } & Omit<RoutedPayload, "skill_id">;

// ---------------------------------------------------------------------------
// LLM transient retry trace event payload
// ---------------------------------------------------------------------------

export type LlmRetryingPayload = {
  model_name: string;
  /** The model's display name; absent on rows written before it. */
  model_display_name?: string | null;
  status_code: number | null;
  /**
   * What a provider error reported inside the stream was:
   * `overloaded`, `rate_limited`, `unavailable`, `timeout`, `server_error`,
   * `invalid_request`, `auth`, `permission`, `not_found`, `billing`, or
   * `provider_error` when nothing says. Absent or null for an HTTP or
   * network error, and on rows written before it.
   */
  error_kind?: string | null;
  /** The retry's number, 1-based (of `max_attempts`). */
  attempt: number;
  /** The model's `max_retries`; absent on rows written before it. */
  max_attempts?: number | null;
  /** The real wait before this retry, in ms; absent before it. */
  wait_ms?: number | null;
  /** Deprecated alias of `wait_ms`, kept for one release. */
  retry_after_ms?: number | null;
  /** What set the wait; absent on rows written before it. */
  wait_source?: LlmRetryWaitSource | null;
  /**
   * The provider's rate-limit headers — recorded for Detailed
   * view only, never used for timing; omitted when the reply had none.
   */
  rate_limit?: LlmRateLimitInfo | null;
};

/** What set an `llm_retrying` wait. */
export type LlmRetryWaitSource =
  | "retry_after"
  | "exponential_jitter"
  | "fixed"
  /** No Retry-After, but an exhausted quota's reset set the wait. */
  | "rate_limit_reset";

/**
 * The allow-listed rate-limit headers of a retried reply
 * (`backend/providers/retry_policy.py::rate_limit_info`). Raw header values,
 * each cut to a bounded length — their formats differ by provider.
 */
export type LlmRateLimitInfo = {
  /** The raw Retry-After header (`retry-after-ms` as `"<n>ms"`). */
  retry_after?: string;
  /** Header name → value, e.g. `{"x-ratelimit-remaining-requests": "0"}`. */
  remaining?: Record<string, string>;
  /** Header name → value, e.g. `{"x-ratelimit-reset-requests": "12s"}`. */
  reset?: Record<string, string>;
  /**
   * Header name → the moment its reset value names (ISO 8601, UTC), parsed
   * once by the backend; only the headers that parsed. Absent
   * on rows written before it — read `reset` then.
   */
  reset_at?: Record<string, string>;
};

// ---------------------------------------------------------------------------
// LLM backup model fallback trace event payload
// ---------------------------------------------------------------------------

export type LlmFallbackPayload = {
  from_model: string;
  to_model: string | null;
  status_code: number | null;
  /** See `LlmRetryingPayload.error_kind`. */
  error_kind?: string | null;
  /**
   * Why the walk moved on. `retry_after_exceeds_cap`: the
   * provider asked for a wait longer than the model's
   * `retry_after_max_seconds` — `requested_wait_ms` carries it.
   */
  reason: "retry_exhausted" | "model_error" | "retry_after_exceeds_cap";
  /** The provider's requested wait, on `retry_after_exceeds_cap`. */
  requested_wait_ms?: number | null;
  /** What said so: `retry_after` or `rate_limit_reset`; absent before it. */
  wait_source?: "retry_after" | "rate_limit_reset" | null;
  /** The chain the backup came from; absent on rows written before it. */
  via_chain?: string | null;
  /**
   * The backup's display name (`llm_models.display_name`)
   * — `to_model` is the provider's model identifier. What the recovery line
   * names under Detailed view; absent on rows written before it.
   */
  to_model_display_name?: string | null;
  /** The failed model's display name; absent on rows written before it. */
  from_model_display_name?: string | null;
  /** The backup's position in the setting's expanded list. */
  to_backup_position?: number | null;
};

// ---------------------------------------------------------------------------
// LLM backup skipped trace event payload: the fallback
// walk did not call this backup of the expanded list.
// ---------------------------------------------------------------------------

export type LlmFallbackSkippedPayload = {
  model: string;
  /** The backup's display name and list position; absent before it. */
  model_display_name?: string | null;
  backup_position?: number | null;
  reason: "model_disabled" | "provider_disabled" | "unavailable" | "attachments_unreadable";
  via_chain: string | null;
};

// ---------------------------------------------------------------------------
// LLM permanent provider refusal trace event payload: the
// model's provider refused the request for good (credits, card, key, access,
// unknown model) and no backup answered. Shown only in the Detailed view /
// debug — the employee's error text never carries `message` (it can hold
// account links).
// ---------------------------------------------------------------------------

export type LlmRefusalCategory =
  | "billing"
  | "auth"
  | "forbidden"
  | "not_found"
  | "too_long"
  | "rejected";

export type LlmRefusedPayload = {
  /** The provider's model identifier. */
  model?: string | null;
  /** The model's display name (`llm_models.display_name`). */
  model_display_name?: string | null;
  /** The HTTP status; null for an in-stream error that carried none. */
  status_code: number | null;
  /** The provider's own code: Gemini `status`, OpenAI-compatible `code`/`type`, Anthropic `error.type`. */
  provider_code: string | null;
  category: LlmRefusalCategory;
  /** The provider's message, bounded server-side, with every link replaced by `[link]`. */
  message: string;
};

// ---------------------------------------------------------------------------
// The history one model call was sent: counts and sizes, never
// message text. One row per attempt, a backup's included.
// ---------------------------------------------------------------------------

export type HistoryFitCall =
  | "routing"
  | "persona_run"
  | "continue"
  | "regenerate"
  | "synthesis"
  | "admin_assistant";

export type HistoryFitPayload = {
  call: HistoryFitCall;
  /** Messages of the candidate history this call carries. */
  messages_sent: number;
  /** The candidate's size after the cap and the automation run boundary. */
  messages_available: number;
  /** The sent history's estimated size in tokens. */
  estimated_tokens: number;
  /** The room the model's window left for history; null when it has none recorded. */
  room_tokens: number | null;
  /** Characters per token used for the estimate. */
  ratio: number;
  ratio_source: "measured" | "default";
  /** The model's display name. */
  model: string;
  model_identifier?: string | null;
  model_id?: string | null;
  trimmed: boolean;
  /** `routing_tail` on the Supervisor's routing call: the stored summary plus only the last few messages. */
  scope?: "routing_tail";
  /** present only when the conversation may summarise. */
  summary_tokens?: number;
  summary_through_sequence?: number | null;
  /** Older messages were folded into the rolling summary for this call. */
  summarised?: boolean;
  /**
   * present only when the load could not decrypt some stored messages
   * and left them out: how many, and their sequences (at most 50), never content.
   */
  skipped_unreadable?: { count: number; sequences: number[] };
};

// ---------------------------------------------------------------------------
// An old tool result replaced by a stub inside one answer: ids, the
// tool's name and sizes in characters, never the result's text.
// ---------------------------------------------------------------------------

export type ToolResultCompactedPayload = {
  /** The tool's model-facing name. */
  tool: string;
  tool_call_id: string;
  /** The `read_more` id that shows the result again. */
  call: string;
  /** The result in full. */
  full_chars: number;
  /** What it was in the context before the stub. */
  sent_chars: number;
  stub_chars: number;
  /** The context estimate (tokens) before this stub, against the line. */
  estimated_tokens: number;
  threshold_tokens: number;
};

// ---------------------------------------------------------------------------
// Rolling conversation summary. Ranges and sizes only - the
// summary text is never in a trace row.
// ---------------------------------------------------------------------------

export type ConversationSummarisedPayload = {
  call: HistoryFitCall;
  scope: "conversation" | "admin";
  from_sequence: number;
  through_sequence: number;
  messages_summarised: number;
  batches: number;
  input_tokens_estimate: number;
  summary_tokens_before: number;
  summary_tokens_after: number;
  /** The conversation's first summary (the thread line goes at this turn). */
  first: boolean;
  /** A model rejected the request as too long, so half of what was sent was folded. */
  reactive: boolean;
  /** Only part of the dropped messages fit this update; the next turn does the rest. */
  partial?: boolean;
  marker_sequence?: number | null;
  model: string;
  model_id?: string | null;
};

export type ConversationSummaryFailedPayload = {
  call: HistoryFitCall;
  scope: "conversation" | "admin";
  reason: "no_model" | "model_error" | "empty" | "race";
  from_sequence: number;
  through_sequence: number;
  reactive: boolean;
};

// ---------------------------------------------------------------------------
// LLM final answer regenerated after a mid-stream drop; the
// display names.
// ---------------------------------------------------------------------------

export type LlmStreamRegeneratedPayload = {
  reason: "connection_dropped" | "model_error";
  model: "backup" | "same";
  from_model: string | null;
  to_model: string | null;
  from_model_display_name?: string | null;
  to_model_display_name?: string | null;
  status_code: number | null;
  /** See `LlmRetryingPayload.error_kind`. */
  error_kind?: string | null;
  error: string;
};

// ---------------------------------------------------------------------------
// The models one agent step and purpose called — written once
// when the step ends. `usage` (aligned with `models`) reaches a client only
// on a DEBUG turn.
// ---------------------------------------------------------------------------

export type LlmStepModel = {
  display_name: string;
  identifier: string;
  provider: string | null;
  role: "primary" | "backup";
  /** Set on a backup: its position in the setting's expanded list. */
  backup_position?: number;
  /** Set on a backup that came from a chain. */
  via_chain?: string;
  calls: number;
  retries: number;
  /** True when none of this model's calls answered. */
  failed: boolean;
};

export type LlmStepUsage = {
  input_tokens: number;
  output_tokens: number;
  requests: number;
};

export type LlmStepModelsPayload = {
  /** The step's purpose — `MODEL_STEP_PURPOSES` (`backend/constants.py`). */
  purpose: string;
  models: LlmStepModel[];
  usage?: LlmStepUsage[];
};

// ---------------------------------------------------------------------------
// Output validation retry trace event payload
// Emitted when the LLM returns a value outside the closed-set enum and
// pydantic-ai auto-corrects it (route group / skill selection).
// ---------------------------------------------------------------------------

export type OutputValidationRetryPayload = {
  agent_purpose: string;
  attempt: number;
  rejected: Record<string, unknown> | null;
  feedback: string;
};

// ---------------------------------------------------------------------------
// Direct-answer trace event payload
// Emitted when the Supervisor answers without routing to any Skill Group —
// no tool was called.
// ---------------------------------------------------------------------------

export type DirectAnswerPayload = {
  reason: string;
};

// ---------------------------------------------------------------------------
// Chat Policy guard trace event payload
// Emitted when the guard refuses a turn before routing.
// ---------------------------------------------------------------------------

export type PolicyBlockedPayload = {
  reason: string;
};

// ---------------------------------------------------------------------------
// Step-limit-reached trace event payload
// Emitted when the multi-step subagent loop hits the answer's hard tool-call
// limit and stops early; the turn still synthesises an answer from partial
// results. `cap` is the effective limit (the lowest hard limit
// across the conversation's selected personas).
// ---------------------------------------------------------------------------

export type StepLimitReachedPayload = {
  completed_calls: number;
  cap: number;
};

// ---------------------------------------------------------------------------
// Repeat-call guard trace event payload
// Emitted when a subagent run's tool call is identical (same server + tool +
// normalised arguments) to an earlier successful one: nothing was
// dispatched — the earlier result was replayed (a read or unclassified
// tool), the call was refused (an explicitly mutating tool — `mutating` true
// only then), or the loop ended with an answer from the results
// gathered (the 3rd identical call).
// ---------------------------------------------------------------------------

export type ToolCallDeduplicatedPayload = {
  persona_name: string;
  mcp_server: string;
  mcp_tool: string;
  // >= 2: the count spans the whole run, including a transient-error retry
  // of the loop (the guard's record survives it), so a retried attempt's
  // first identical call can already carry 2 or 3.
  repeat: number;
  mutating: boolean;
  action: "replayed" | "refused" | "ended_loop";
};
