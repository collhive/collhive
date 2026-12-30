// Adapter interface, context, and hook
export type {
  DeclinedConsents,
  GrantedLocalConsent,
  LocalDispatchReply,
  LocalDispatchRequest,
  PlatformAdapter,
  Transport,
} from "./adapter";
export { PlatformAdapterProvider, useAdapter } from "./adapter";
// Files in and out: upload rules, previews, downloads
export type {
  AttachableFile,
  SandboxFilePolicy,
  SaveFile,
  UploadFailure,
} from "./attachmentFiles";
export {
  downloadAttachmentFile,
  fetchRasterPreview,
  formatBytes,
  isModelReadableType,
  isRasterPreviewType,
  maxBytesFor,
  NO_SANDBOX_FILES,
  NOT_ACCEPTED_WITHOUT_ENVIRONMENT,
  PREVIEW_MAX_BYTES,
  RASTER_PREVIEW_MIME_TYPES,
  sandboxFilePolicy,
  saveBlobInBrowser,
  UPLOAD_429_RETRY_DELAYS_MS,
  uploadFailure,
  validateAttachableFiles,
} from "./attachmentFiles";
// Automation rename limits
export { AUTOMATION_NAME_MAX_LENGTH, normalizeAutomationName } from "./automationName";
// Clipboard copy (secure-context-safe)
export { copyText } from "./clipboard";
// The sidebar dots and the user channel
export type { UserChannelFrame } from "./conversationActivity";
export {
  ACTIVITY_LABELS,
  ACTIVITY_PRECEDENCE,
  aggregateActivity,
  aggregateActivityLabel,
  applyUserChannelFrame,
  FrameJournal,
  isEndActivity,
  isUserChannelFrame,
  reapplyFrames,
} from "./conversationActivity";
// The in-memory cache of opened conversations
export {
  type CachedConversation,
  CONVERSATION_CACHE_MAX,
  cacheConversationDetail,
  cacheConversationTurns,
  clearConversationCache,
  clearConversationEntries,
  dropCachedConversation,
  peekCachedConversation,
  setCachedDraft,
  setConversationCacheUser,
  settledTurns,
  touchCachedConversation,
} from "./conversationCache";
// Conversation rename limits
export { CONVERSATION_TITLE_MAX_LENGTH, normalizeConversationTitle } from "./conversationTitle";
// The Dashboard: its pure model and its read
export {
  confirmToPrompt,
  countLabel,
  DASHBOARD_COMING_UP_DAYS,
  DASHBOARD_SECTION_LIMIT,
  type DashboardItem,
  type DashboardItemKind,
  type DashboardModel,
  type DashboardSection,
  deriveDashboard,
} from "./dashboardModel";
// The compact bubble's running line and the turn's own activity dot
export { describeProgress, hasMoreSpecificLine, progressFromWire } from "./describeProgress";
// The saved-draft feature's words and the pill label (part 2)
export {
  DISCARD_DRAFT_LABEL,
  DRAFT_DISCARD_FAILED,
  DRAFT_DISCARDED_ANNOUNCEMENT,
  DRAFT_DISCARDED_LABEL,
  DRAFT_PILL_PREVIEW_CHARS,
  DRAFT_RESTORED_ANNOUNCEMENT,
  DRAFT_SAVE_FAILED,
  DRAFT_SAVED_ANNOUNCEMENT,
  DRAFT_UNDO_FAILED,
  DRAFT_UNDO_SECONDS,
  draftPillLabel,
  SAVE_DRAFT_LABEL,
  UNDO_DRAFT_ARIA_LABEL,
  UNDO_DRAFT_LABEL,
} from "./draft";
// Durations in words (the retry countdown and the trace lines)
export { formatDuration, parseDurationHeader } from "./duration";
// The "Starting «…» environment…" line
export { applyEnvironmentStatus, environmentLine } from "./environmentStatus";
// Id generation (secure-context-safe / RN-safe)
export { newId } from "./id";
// Attachment limits (client-side mirrors; server is authoritative)
export {
  ATTACHMENT_ALLOWED_MIME_TYPES,
  ATTACHMENT_DOCUMENT_MIME_TYPES,
  ATTACHMENT_IMAGE_MIME_TYPES,
  ATTACHMENT_MAX_BYTES,
  ATTACHMENT_MAX_COUNT,
  ATTACHMENT_MAX_DOCUMENT_BYTES,
  isDocumentMimeType,
  isImageMimeType,
} from "./imageAttachmentLimits";
// The conversation the user was last in on this device
export {
  forgetLastConversation,
  NEW_CHAT_REMEMBERED,
  readLastConversation,
  rememberLastConversation,
} from "./lastConversation";
// A turn running elsewhere — "last seen alive"
export type { LastSeenAliveNote } from "./lastSeenAlive";
export {
  ANSWER_STOPPED,
  HEARTBEAT_STALE_MS,
  lastSeenAliveNote,
  STILL_WORKING_ELSEWHERE,
  TURN_SILENCE_CHECK_MS,
  TURN_SILENCE_REREAD_MS,
  useLastSeenAge,
} from "./lastSeenAlive";
export {
  handleExpiresAt,
  LIVE_VIEW_CHAT_RETRY_BOUND_MS,
  openLiveViewRetrying,
} from "./liveViewOpen";
export type { LivePart } from "./liveViewParts";
export { LivePartReader } from "./liveViewParts";
// Local user settings
export type { LocalUserSettings, PersonaCardSection } from "./localUserSettings";
export {
  clearComposerTexts,
  clearSetting,
  dropComposerText,
  getComposerText,
  getDeliveryStripCollapsed,
  getLastConversation,
  getPersonaCardSection,
  getSetting,
  NEW_CHAT_COMPOSER_KEY,
  PERSONA_CARD_SECTION_DEFAULTS,
  setComposerText,
  setComposerUser,
  setDeliveryStripCollapsed,
  setLastConversation,
  setPersonaCardSection,
  setSetting,
} from "./localUserSettings";
// Markdown answers (one parser + allow-list; every surface draws the tree)
export type {
  MdAlign,
  MdBlock,
  MdDocument,
  MdInline,
  MdListItem,
  ParseBudgetState,
  ParseOptions,
} from "./markdown";
export {
  BLOCK_DELIMITER_LIMIT,
  DELIMITER_RUN_LIMIT,
  hostOf,
  isPathologicalMarkdown,
  MAX_MARKDOWN_CHARS,
  needsWholeParse,
  PARSE_BUDGET_MS,
  parseMarkdown,
  parseMarkdownWhole,
  plainText,
  safeHref,
  writtenHostOf,
} from "./markdown";
// Detailed view lines that name models (shared across web, desktop,
// the Admin Assistant and mobile)
export {
  describeConversationSummarised,
  describeConversationSummaryFailed,
  describeFallback,
  describeHistoryFit,
  describeRateLimit,
  describeRefusalCategory,
  describeRefused,
  describeRegenerated,
  describeRetryAttempt,
  describeRetrying,
  describeSkipped,
  describeStepModels,
  STEP_PURPOSE_LABELS,
} from "./modelLabels";
// Persona selection rules (re-pick — shared across web, electron, mobile)
export type { ConversationPersonaBlock } from "./personaSelection";
export {
  blockOffersRepick,
  conversationPersonaBlock,
  conversationPersonaBlockNotice,
  DROPPED_OUT_NOTICE,
  defaultPersonaSelection,
  isPersonaSelectionMissing,
  MONITORING_NOTICE,
  NEVER_SELECTED_NOTICE,
  REPICK_ACTION_LABEL,
} from "./personaSelection";
export type { PollAutomationRunOptions } from "./pollAutomationRun";
export { pollAutomationRunUntilTerminal } from "./pollAutomationRun";
// The composer's prompt history — the ↑/↓ walk and the search list
export type { WalkStash, WalkState, WalkStep } from "./promptHistory";
export {
  caretOnFirstLine,
  caretOnLastLine,
  PROMPT_HISTORY_BUTTON_LABEL,
  PROMPT_HISTORY_EMPTY_TEXT,
  PROMPT_HISTORY_ERROR_TEXT,
  PROMPT_HISTORY_LIST_LABEL,
  PROMPT_HISTORY_LOADING_TEXT,
  PROMPT_HISTORY_NO_MATCH_TEXT,
  PROMPT_HISTORY_SEARCH_DEBOUNCE_MS,
  PROMPT_HISTORY_SEARCH_LABEL,
  PROMPT_HISTORY_SEARCH_LIMIT,
  PROMPT_HISTORY_SEARCH_PLACEHOLDER,
  PROMPT_HISTORY_WALK_LIMIT,
  promptHistoryAnnouncement,
  restorableSkill,
  WALK_IDLE,
  walkBack,
  walkForward,
} from "./promptHistory";
export type { PushDevice, PushSubscriptionData, PushSupport } from "./pushDevice";
export {
  NOTIFICATIONS_BLOCKED,
  NOTIFICATIONS_BOX_HINTS,
  NOTIFICATIONS_BOX_LABELS,
  NOTIFICATIONS_BOXES_LABEL,
  NOTIFICATIONS_INTRO,
  NOTIFICATIONS_LOAD_ERROR,
  NOTIFICATIONS_NEEDS_INSTALL,
  NOTIFICATIONS_NOT_GRANTED,
  NOTIFICATIONS_SAVE_ERROR,
  NOTIFICATIONS_SWITCH_LABEL,
  NOTIFICATIONS_TITLE,
  NOTIFICATIONS_TURN_OFF_ERROR,
  NOTIFICATIONS_TURN_ON_ERROR,
  NOTIFICATIONS_UNSUPPORTED,
  NOTIFICATIONS_WORKSPACE_OFF,
  PUSH_PRESENCE_HEARTBEAT_MS,
} from "./pushDevice";
export {
  isFinalReadFailure,
  READ_FAILING_NOTICE_MS,
  readRetryDelayMs,
  SEND_HELD_FAILING_REASON,
  SEND_HELD_REASON,
  sendHeldReason,
} from "./readRetry";
// The bubble's recovery line and its retry countdown
export type { RecoveryNote, RecoveryNoteOpts } from "./recovery";
export { recoveryNote } from "./recovery";
// ↻ Retry of a failed turn
export { regenerationNote } from "./regeneration";
// DEBUG: the context a model call was sent, as a readable view and as copyable text
export type {
  RequestContextView,
  RequestEntryView,
  RequestSizesView,
  RequestToolView,
} from "./requestContext";
export {
  describeRequestPurpose,
  describeRequestSizes,
  describeRequestTitle,
  finalAnswerCallSequence,
  formatRequestContext,
  parseRequestPayload,
} from "./requestContext";
export type { ResetWhen } from "./resetTime";
// A rate-limit reset as a clock time or a relative wait
export { formatResetWhen } from "./resetTime";
export {
  CUT_OFF_CONTEXT_NOTE,
  CUT_OFF_NOTE,
  canContinue,
  canOfferRetry,
  canResumeTurn,
  canStopTurns,
  cutOffNote,
  joinContinuation,
  STOPPED_ANSWER_NOTE,
  STOPPED_TURN_DETAIL,
  WAITING_FOR_OTHER_CONVERSATIONS,
  WAITING_FOR_SERVER,
  WAITING_TO_START,
  waitingLabel,
} from "./retry";
// ↻ Retry / Continue of a failed automation run
export type { RunRedoKind } from "./runRedo";
export { runRedoErrorMessage, runWroteTools, useRunRedo } from "./runRedo";
export { SAVE_AS_DISMISS_FAILED_TEXT, SAVE_AS_DISMISS_LABEL, saveAsLabel } from "./saveAs";
export {
  SECRET_COPIED_ANNOUNCEMENT,
  SECRET_COPIED_LABEL,
  SECRET_COPY_LABEL,
  SECRET_DISMISS_CANCEL_LABEL,
  SECRET_DISMISS_CONFIRM_LABEL,
  SECRET_DISMISS_CONFIRM_TEXT,
  SECRET_DISMISS_LABEL,
  SECRET_DISMISSED_ANNOUNCEMENT,
  SECRET_FOOTNOTE,
  SECRET_HIDE_LABEL,
  SECRET_LOAD_FAILED_TEXT,
  SECRET_MASK,
  SECRET_REVEAL_LABEL,
  SECRET_REVEALED_ANNOUNCEMENT,
  SECRET_UNAVAILABLE_TEXT,
  secretMaskedAccessibilityLabel,
} from "./secretReveal";
// A service's tool call in the Detailed view
export type { ServiceCallPayload } from "./serviceCall";
export { describeServiceCall, serviceCallDebugLogs } from "./serviceCall";
// Explicit skill invocation — the `/` picker (shared across web, electron, mobile)
export type { InvocableSkill, InvokedSkill } from "./skillInvocation";
export {
  extraToolsLabel,
  filterInvocable,
  invocableSkills,
  PERSONAL_SKILL_LABEL,
  PERSONAL_SKILL_MARKER_TEXT,
  PERSONAL_SKILL_MARKER_WORDS,
  slashQuery,
} from "./skillInvocation";
// The "Earlier messages were summarised" thread line and its Show summary control
export {
  SUMMARY_EMPTY_TEXT,
  SUMMARY_ERROR_TEXT,
  SUMMARY_HIDE_LABEL,
  SUMMARY_LOADING_TEXT,
  SUMMARY_NOTE_TEXT,
  SUMMARY_SHOW_LABEL,
  type SummaryToggle,
  useSummaryToggle,
} from "./summaryNote";
export {
  TOOL_ASK_GRANTS_EMPTY,
  TOOL_ASK_GRANTS_INACTIVE_NOTE,
  TOOL_ASK_GRANTS_INTRO,
  TOOL_ASK_GRANTS_LOAD_ERROR,
  TOOL_ASK_GRANTS_REVOKE_ALL_CONFIRM,
  TOOL_ASK_GRANTS_REVOKE_ALL_LABEL,
  TOOL_ASK_GRANTS_REVOKE_ERROR,
  TOOL_ASK_GRANTS_REVOKE_LABEL,
  TOOL_ASK_GRANTS_TITLE,
} from "./toolAskGrants";
// A tool call's arguments in the Detailed view's trace (shared across web,
// desktop, mobile)
export {
  describeToolCalled,
  hasToolCallArgs,
  isSecretArgKey,
  TOOL_ARGS_BLOCK_BUDGET,
  TOOL_ARGS_LINE_BUDGET,
  TOOL_ARGS_MASK,
  TOOL_ARGS_UNSERIALISABLE,
  TOOL_ARGS_VALUE_BUDGET,
  toolCallArgsBlock,
  toolCallArgsOneLine,
  traceEventArgumentsBlock,
} from "./toolCallArgs";
// The `ask_user` tool's question card (shared across web, desktop, mobile)
export {
  describeToolConfirm,
  TOOL_CONFIRM_ANNOUNCEMENT,
  TOOL_CONFIRM_APPROVE_LABEL,
  TOOL_CONFIRM_DECLINE_LABEL,
  TOOL_CONFIRM_DONT_ASK_AGAIN_HINT,
  TOOL_CONFIRM_DONT_ASK_AGAIN_LABEL,
  TOOL_CONFIRM_HEADING,
  TOOL_CONFIRM_HINT,
  TOOL_CONFIRM_SENDING_LABEL,
  TOOL_CONFIRM_SUBTEXT,
  toolConfirmMoreText,
  toolConfirmValue,
} from "./toolConfirm";
// The soft tool-call limit's pause (shared across web, desktop, mobile)
export {
  describeToolLimitPaused,
  NEEDS_DESKTOP_TEXT,
  TOOL_LIMIT_CONTINUE_LABEL,
  TOOL_LIMIT_STOP_LABEL,
  toolLimitPromptText,
} from "./toolLimit";
export { applyToolLive, endToolLive } from "./toolLive";
// A tool result cut before the model saw it — the Detailed view's size note
export {
  describeModelCut,
  describeToolResult,
  describeToolResultCompacted,
} from "./toolResultCut";
// The quiet "earlier tool results were compacted" line under an answer
export { TOOL_RESULTS_COMPACTED_NOTE_TEXT } from "./toolResultsCompactedNote";
// Trace: a granted access check merged into the row it authorises
export type { TraceRow } from "./traceGrants";
export { ACCESS_GRANTED_LABEL, mergeGrantedChecks } from "./traceGrants";
// A trace row's own date and time
export { formatTraceTimestamp, MONTH_ABBREVIATIONS, pad2 } from "./traceTimestamp";
export { turnActivity } from "./turnActivity";
// The engine's "a turn is in flight" rule (streaming, or paused for a consent/credential)
export { anyTurnInFlight, isTurnInFlight, sendingBlocked } from "./turnInFlight";
// Types
export type {
  ConsentStatus,
  ConsultMarker,
  CredentialStatus,
  EnvironmentStart,
  LastSeenAlive,
  PendingAttachment,
  Persona,
  RetryWait,
  RunRetryInfo,
  SaveAsSuggestion,
  SystemNote,
  ToolConfirmArgument,
  ToolConfirmPrompt,
  ToolLimitPrompt,
  ToolLive,
  Turn,
  TurnFile,
  TurnProgress,
  TurnSecret,
  UserAttachment,
  UserChoiceCard,
  UserChoiceOption,
  UserChoicePrompt,
  UserChoiceSecret,
} from "./types";
// The quiet "This message can't be read." line standing in for a stored message the server could not decrypt
export { UNREADABLE_NOTE_TEXT } from "./unreadableNote";
// Tokens and estimated cost per answer, conversation and user
export {
  formatCostUsd,
  formatTokenCount,
  usageFigures,
  usageLine,
  usageModels,
  usageSplit,
} from "./usageFormat";
export type { ChatEngineOpts } from "./useChatEngine";
// Headless chat engine
export { buildHydratedTurns, useChatEngine } from "./useChatEngine";
// Conversations hooks (shared across web, electron, mobile)
export { useConversation } from "./useConversation";
export {
  CONVERSATION_GROUP_COLLAPSED_COUNT,
  CONVERSATION_GROUP_PAGE_SIZE,
  useConversationGroups,
} from "./useConversationGroups";
export { useConversations } from "./useConversations";
// The retry countdown's ticking clock
export { useCountdown } from "./useCountdown";
export { DASHBOARD_HOLD_MAX_MS, DASHBOARD_REFETCH_DELAY_MS, useDashboard } from "./useDashboard";
// Deliveries hook (shared across web, electron, mobile)
export { useDeliveries } from "./useDeliveries";
export type { FileActions } from "./useFileActions";
export { useFileActions } from "./useFileActions";
export { type LastConversationOpts, useLastConversation } from "./useLastConversation";
// Messages hook
export { useMessages } from "./useMessages";
// Tokens hook (shared across web, electron, mobile)
export { useMyTokens } from "./useMyTokens";
export type { PendingCardFocusOptions } from "./usePendingCardFocus";
export { pendingCardId, usePendingCardFocus } from "./usePendingCardFocus";
// Personas hook (shared across web, electron, mobile)
export { usePersonaHistory } from "./usePersonaHistory";
// In-conversation persona re-pick
export type { UsePersonaRepickResult } from "./usePersonaRepick";
export { REPICK_FAILED_MESSAGE, usePersonaRepick } from "./usePersonaRepick";
export { usePersonas } from "./usePersonas";
export type { PromptHistoryApi } from "./usePromptHistory";
export { usePromptHistory } from "./usePromptHistory";
export type { PromptHistorySearch } from "./usePromptHistorySearch";
export { usePromptHistorySearch } from "./usePromptHistorySearch";
export {
  canSubmitSecret,
  canSubmitUserChoice,
  describeUserChoice,
  secretTargetLine,
  toUserChoiceCard,
  USER_CHOICE_ANNOUNCEMENT,
  USER_CHOICE_FRAMING,
  USER_CHOICE_OTHER_LABEL,
  USER_CHOICE_OTHER_MAX_CHARS,
  USER_CHOICE_OTHER_PLACEHOLDER,
  USER_CHOICE_SECRET_ANNOUNCEMENT,
  USER_CHOICE_SECRET_FIELD_LABEL,
  USER_CHOICE_SECRET_MAX_CHARS,
  USER_CHOICE_SECRET_PRIVACY,
  USER_CHOICE_SKIP_LABEL,
  USER_CHOICE_SKIPPED_TEXT,
  USER_CHOICE_SUBMIT_LABEL,
  userChoiceSummary,
} from "./userChoice";
// Skills hook (shared across web, electron, mobile)
export type { EmployeeSkill } from "./useSkills";
export { useSkills } from "./useSkills";
export { WORKSPACE_DAEMONS_RESTARTED_NOTE_TEXT } from "./workspaceDaemonsRestartedNote";
