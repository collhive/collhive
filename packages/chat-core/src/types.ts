import type { AnswerCheckOut, TraceEventFrame, UsageOut } from "@collhive/types";

/**
 * A file held in the composer. It is uploaded as soon as it is attached
 *`attachmentId` is the server's id once `state` is
 * `"ready"`, and the chat frame names it in `attachment_ids`. No bytes are
 * ever sent inline.
 */
export interface PendingAttachment {
  /** Stable local id for React keying / removal. */
  id: string;
  media_type: string;
  /** Original filename. */
  name: string;
  /** Plaintext size in bytes. */
  size: number;
  /** The file itself: the composer preview (raster only) and a retry. */
  blob: Blob;
  state: "uploading" | "ready" | "error";
  /** The server's id for the upload, once `state === "ready"`. */
  attachmentId?: string;
  /** Why the upload failed, for the chip. */
  error?: string;
  /** Whether the chip offers a Retry button. */
  retryable?: boolean;
  /** No model reads this type directly; only the environment's tools do. */
  sandboxOnly: boolean;
}

/** A file attached to a message, as metadata (download through its id). */
export interface TurnFile {
  id: string;
  filename: string;
  media_type: string;
  byte_size: number;
}

/** A user-attached file a model reads (image or document). */
export interface UserAttachment {
  /** The server's attachment id, when known. */
  id?: string | null;
  /** Base64 bytes, when read back from a stored message. */
  data?: string;
  /** The file itself, for a message sent in this session. */
  blob?: Blob;
  media_type: string;
  filename?: string | null;
}

export interface Persona {
  name: string;
  iconUrl: string | null;
  description: string | null;
}

export type ConsentStatus = {
  type: "needs_consent" | "consent_declined";
  mcp_server_id: string;
  mcp_server_name: string;
  reason: "initial" | "renewal" | "insufficient_scope";
  authorize_url: string;
};

/**
 * The per-user static-credential counterpart to `ConsentStatus`.
 * Sent as the `needs_credential` WS frame when a tool call hits a
 * `credential_scope=per_user` MCP server with no credential stored yet for
 * the caller. No popup/redirect step (unlike OAuth): the employee surfaces
 * render a credential form in place — one field for `"bearer"`/`"header"`,
 * username+password for `"basic"` (see `CredentialForm` in @collhive/chat-ui).
 */
export type CredentialStatus = {
  type: "needs_credential";
  mcp_server_id: string;
  mcp_server_name: string;
  credential_scheme: "bearer" | "basic" | "header";
};

/**
 * Tracks one turn's `consult_persona` handoff from the `persona_consulted` trace event stream — at most ONE
 * SUCCESSFUL/RELAYED marker per turn (`MAX_HANDOFFS_PER_TURN = 1`, enforced
 * backend-side), though the turn can carry a SECOND, REFUSED
 * `persona_consulted` attempt too (the handoff-limit denial that firing the
 * budget produces — see below). Created only when a `"started"` event is
 * seen, then updated in place as a terminal event arrives for the SAME
 * target (`useChatEngine.ts`'s reducer checks both the target —
 * `personaId` + `skillId`, and that the marker isn't already
 * terminal before applying an update).
 *
 * A guard-refused consult writes only its own terminal event, with no
 * preceding `"started"` for ITS OWN target — see
 * `backend/agents/groups/base.py::_check_consult_guards`. This is true for
 * BOTH ways a consult can be refused, but they differ in whether a
 * `ConsultMarker` already exists when the refusal arrives: an RBAC/disabled
 * denial on a turn's ONLY consult attempt arrives with no marker at all (`t.consult`
 * is `undefined`), so it produces no divider — only the trace line via
 * `TracePanel`. The handoff-LIMIT denial, by construction, can only ever
 * fire on a SECOND attempt in the same turn (the budget is checked before
 * any `"started"` is written), so a marker from the FIRST, successful
 * consult already exists and must NOT be overwritten by the second
 * attempt's refusal — the target/status guard above is what keeps that
 * first marker intact. Correcting an earlier
 * fix: the second attempt need not target a DIFFERENT persona — the
 * backend's own pinned sequence
 * (`test_consult_second_attempt_in_one_turn_refused`) is the SAME persona
 * twice (`started(X) → success(X) → limit(X)`, since there is only one
 * grantable target in that test's world), which is exactly why the guard
 * needs BOTH conjuncts: the target match alone doesn't protect a same-persona
 * refusal, only the `status !== "started"` (already-terminal) conjunct
 * does.
 */
export type ConsultMarker = {
  /** The consulted persona's display name — `PersonaConsultedPayload.target_persona_name`. */
  personaName: string;
  /** `PersonaConsultedPayload.target_persona_id`. */
  personaId: string;
  /** `PersonaConsultedPayload.target_skill_id` — the consulted skill's opaque
   * id on a older row; `null` (a consult targets a
   * persona, never one of its skills). */
  skillId: string | null;
  /** `PersonaConsultedPayload.status` of the most recently seen event for this consult. */
  status: "started" | "success" | "rbac_denied" | "error" | "limit";
  /** `PersonaConsultedPayload.tool_calls` from the terminal event; 0 while `status === "started"`. */
  toolCalls: number;
  /**
   * `responseText.length` at the moment the `"started"` event was recorded —
   * the split point between pre-consult and post-consult assistant text
   * (`MessageBubble.tsx` renders `ConsultDivider` between the two slices).
   * In practice this is almost always `0` today (see `ConsultDivider.tsx`'s
   * own docstring for why), but it's computed rather than hardcoded so a
   * future architecture change that streams pre-consult text is handled for
   * free.
   */
  splitAt: number;
};

/**
 * The soft tool-call limit's pause, waiting for the employee:
 * from the turn's `tool_limit_prompt` frame (or the stored question of a
 * paused turn, `ActiveTurnOut.question`). The turn
 * is paused - it holds no task - and the question has NO time limit: it is
 * cleared when the employee answers (`answerToolLimitPrompt`, from this or
 * another device), the turn is stopped, or the turn goes on.
 */
export type ToolLimitPrompt = {
  /** Echoed on the `tool_limit_reply` frame. */
  requestId: string;
  callsMade: number;
  softLimit: number;
  /** The answer's hard limit, or `null` when it has none. */
  hardLimit: number | null;
};

/**
 * What a SECRET `ask_user` question is for (decision 2026-12-29): the card has one masked field
 * instead of options, and what is typed goes to one tool and never to the assistant. Plain text
 * written by the model; never a value.
 */
export type UserChoiceSecret = {
  /** What the value is, e.g. "Password for your example.com account". */
  label: string;
  /** The tool that will use it, as "Server · tool". */
  tool: string;
  /** The site it is for (`https://host[:port]`), when the assistant named one. */
  origin: string | null;
};

/** One option of an `ask_user` question: plain text, written by the model. */
export type UserChoiceOption = { label: string; description?: string | null };

/**
 * The `ask_user` question a paused turn waits on: from the turn's
 * `user_choice_prompt` frame (or the stored question of a paused turn,
 * `ActiveTurnOut.choice`). Cleared when the employee answers
 * (`answerUserChoice`, from this or another device), the turn is stopped, or the
 * turn goes on (it expires after 24 hours: the server resumes it as if skipped).
 */
export type UserChoicePrompt = {
  /** Echoed on the `user_choice_reply` frame. */
  requestId: string;
  question: string;
  options: UserChoiceOption[];
  /** Checkboxes instead of radios. */
  multiple: boolean;
  /** Offer an "Other" row with a text field. */
  allowOther: boolean;
  /** Set for a secret question: one masked field, no options. */
  secret?: UserChoiceSecret;
};

/** One argument of a tool card: plain text, the value already shortened by the server. */
export type ToolConfirmArgument = { name: string; value: string; truncated: boolean };

/**
 * The tool call a paused turn waits to have approved: from the turn's
 * `tool_confirm_prompt` frame (or the stored card of a paused turn,
 * `ActiveTurnOut.confirm`). A tool set to "Ask before running" (or caught by the
 * workspace default) has NOT run. Cleared when the employee answers
 * (`respondToolConfirm`, from this or another device), the turn is stopped, or the
 * turn goes on (no answer within 24 hours: the server resumes it as Decline).
 * Everything is plain text.
 */
export type ToolConfirmPrompt = {
  /** Echoed on the `tool_confirm_reply` frame. */
  requestId: string;
  /** The tool's display label. */
  tool: string;
  /** Its server's display name. */
  server: string;
  arguments: ToolConfirmArgument[];
  /** How many further arguments the card leaves out. */
  moreArguments: number;
  /**
   * The server offers "Approve and don't ask again" on this card. The
   * client never decides this itself: it is false unless the frame says so.
   */
  dontAskAgainOffered: boolean;
  /** The tool is classified destructive: plain Approve leads, not "don't ask again". */
  destructive: boolean;
};

/**
 * A finished `ask_user` question: the collapsed card ("You chose: …"
 * or "No answer, skipped"). From the employee's own answer while the turn runs
 * (`Turn.userChoices`), then from the stored answer message
 * (`ResponseFrame.user_choices`, `MessageOut.user_choices`).
 */
export type UserChoiceCard = {
  question: string;
  options: UserChoiceOption[];
  multiple: boolean;
  allowOther: boolean;
  /** `skipped`: Skip was pressed; `expired`: nobody answered within 24 hours. */
  outcome: "answered" | "skipped" | "expired";
  /** The option labels chosen. */
  answer: string[];
  /** What was typed under Other. */
  otherText: string | null;
  /** Set for a secret question: the card says "You gave: <label>" and never a value. */
  secret?: UserChoiceSecret;
  /**
   * Set while the card is the employee's own optimistic answer on this device
   * (the prompt's request id): dropped when the server says the question is
   * still open (another device answered first, or this answer was refused).
   */
  pendingRequestId?: string;
};

/**
 * One secret of the reveal box under an answer, WITHOUT its value: the
 * value is fetched on Reveal (`useChatEngine.revealSecret`) from an owner-only route and
 * never held in a turn, a frame or the cache. `url`, `authMode` and `signatureHeader` are
 * what the box shows beside it and are not secret.
 */
/**
 * The chip under an answer: `kind` picks the label ("Save as a skill" /
 * "Automate this"), `request` is the one line it sends as the employee's next message.
 */
export type SaveAsSuggestion = { kind: "skill" | "automation"; request: string };

export type TurnSecret = {
  id: string;
  label: string;
  url: string | null;
  authMode: string | null;
  signatureHeader: string | null;
};

/**
 * A running tool call that may show a live view, from its `tool_live` frame
 * (`Turn.liveViews`). The handle opens the view
 * (`POST /api/live-view/stream`, the handle in the body); nothing is shown until the
 * first frame or line arrives.
 */
export type ToolLive = {
  /** The call's id: the key. */
  callId: string;
  /** The tool's name, for the label and the picture's alt text. */
  tool: string;
  serverId: string;
  serverKind: "service" | "environment";
  /** The most frames per second the call may send. */
  maxFps: number;
  /** What the call may send: `frame` (a picture), `text` (a status line). */
  kinds: Array<"frame" | "text">;
  /** The signed access handle. A secret of this tab: never logged or put in a URL. */
  handle: string;
  /**
   * The call is over (a tool returned, or its trace row arrived) but the view has not been
   * dropped yet: its stream is about to close, and the view finishes what it was doing (the
   * last picture, the final line announced) and then reports its own end.
   */
  ending?: boolean;
};

/**
 * One execution environment's start, from its
 * `environment_status` frames (`Turn.environmentStarts`). `ready` removes the
 * entry, so only `starting` and `failed` are ever held.
 */
export type EnvironmentStart = {
  /**
   * The key: the frame's `environment_id` (two environments may share a
   * display name); the display name when a frame carries no id.
   */
  key: string;
  /** The environment's display name (the frame's `environment`). */
  environment: string;
  state: "starting" | "failed";
  /** A `failed` start's message — fixed employee copy from the backend (never the model's tool error). */
  message?: string;
};

/**
 * One retry's wait, from its `recovery` frame (`Turn.retryWait`).
 */
export type RetryWait = {
  /** The retry's number, 1-based, of `maxAttempts` (the model's `max_retries`). */
  attempt: number;
  maxAttempts: number;
  /** The frame's `wait_ms`: how long the model waits before this retry. */
  waitMs: number;
  /** Wall-clock end of the wait (`Date.now()` at receipt + `waitMs`), in ms. */
  deadline: number;
  /**
   * The retrying model's display name — sent only when the turn's trace
   * streams (Detailed view, or the debug grant); never under `locked_off`
   * without the grant.
   */
  modelName?: string;
  /**
   * The answer has started streaming after this retry: the countdown stops, but the wait is kept, so the line's facts
   * and what was announced do not change under the screen reader.
   */
  ended?: boolean;
};

/**
 * The server's word on a pending turn running elsewhere, as
 * read: `ageMs` is how long ago that turn last beat when the server
 * answered (measured on the database's clock), `readAt` is this client's
 * `Date.now()` when the answer arrived — the age then ticks on locally by
 * the time since, so the client's clock skew never enters it.
 */
/**
 * What a running turn is doing now, from the `progress` frame
 * (or the `turn_state` frame's `progress`, for a reload or a second tab). The
 * names are display names the trace would show this user; the wording is
 * `describeProgress`'s.
 */
export type TurnProgress = {
  kind: "routing" | "routing_next" | "thinking" | "using_tool" | "reading_results" | "consulting";
  /** `using_tool`: the MCP server's or environment's display name. */
  serverName?: string;
  /** `consulting`: the consulted persona's name. */
  personaName?: string;
};

export type LastSeenAlive = { running: boolean; ageMs: number; readAt: number };

export type Turn = {
  id: string;
  userText: string;
  traceEvents: TraceEventFrame[];
  responseText: string;
  errorDetail: string | null;
  status: "pending" | "done" | "error" | "needs_consent" | "consent_declined" | "needs_credential";
  persona: Persona | null;
  consentState: ConsentStatus | null;
  /** Set alongside `status === "needs_credential"`. */
  credentialState: CredentialStatus | null;
  isClarification?: boolean;
  toolImages?: { data: string; media_type: string }[];
  /** User-attached files a model reads: images and documents alike. */
  userAttachments?: UserAttachment[];
  /** The user's sandbox-only uploads (no model reads them), as downloadable metadata. */
  userFiles?: TurnFile[];
  /** Files an execution environment delivered with the reply. */
  files?: TurnFile[];
  /**
   * The next message the answer's turn suggested: from the live
   * `response` frame, or from the stored message on a reload (the server
   * returns it on the conversation's latest message only). The engine offers
   * it (`suggestedPrompt`) only while this is the LAST turn.
   */
  suggestedPrompt?: string;
  /**
   * The "Save as a skill" / "Automate this" chip the answer's turn offered:
   * from the live `response` frame, or from the stored message on a reload (the server
   * returns it on the conversation's latest message only). The thread shows it on the
   * LATEST answer only; Clicking sends `request`, the x clears it (and the stored one).
   */
  saveAsSuggestion?: SaveAsSuggestion;
  /**
   * Set when this turn came from an automation run — both the
   * prompt and result message of a run share the same id. The client draws a
   * "New run" divider above a turn whose `automationRunId` differs from the
   * previous turn's.
   */
  automationRunId?: string | null;
  /**
   * Set on a FAILED automation run's last message of its delivery
   * thread (`MessageOut.run_retry`, the run's owner only): what ↻ Retry and
   * Continue of that run offer. The server decides; the bubble renders it.
   */
  runRetry?: RunRetryInfo;
  /** ISO-8601 timestamp of the turn's first message, used to label the run divider. */
  createdAt?: string;
  /**
   * This turn's `consult_persona` handoff, if any. `hydrateTurns` (`useChatEngine.ts`) rebuilds this from the
   * persisted `persona_consulted` trace events on reload, same as `persona`
   * above is rebuilt from `group_routed` — the trace line also
   * still renders from `traceEvents` regardless (`TracePanel`'s
   * `persona_consulted` case arm).
   */
  consult?: ConsultMarker;
  /**
   * The stored user message this turn ran (`user_message_id`
   * on its `error` / `needs_consent` / `needs_credential` frame, or
   * `MessageOut.id` on reload). ↻ Retry names it in `retry_of`.
   */
  userMessageId?: string | null;
  /** The `error` frame's `retryable`; missing means false. */
  retryable?: boolean;
  /**
   * The failed turn made tool calls before it stopped and the
   * server kept them: Continue (`resume_of` = `userMessageId`) is offered
   * next to ↻ Retry. From the `error` frame's `can_continue` or, on reload,
   * `MessageOut.retry.can_continue`; missing means false. Distinct from the
   * cut-off answer's Continue (`cutOff`, `continue_of`).
   */
  canResume?: boolean;
  /**
   * Writes the turn had already dispatched (`wrote_tools`, as
   * `"<tool> (<server>)"`). Non-empty: ↻ Retry asks first. `null` (a
   * reloaded turn whose writes the server could not determine): ↻ Retry asks
   * a generic "may already have run tools" first.
   */
  wroteTools?: string[] | null;
  /**
   * A reloaded prompt the server says may still be running on
   * another connection (`MessageOut.retry.running`): no ↻ Retry and
   * no "no answer" line, a neutral "still working" note instead.
   */
  stillRunning?: boolean;
  /**
   * A reloaded prompt's turn this client is NOT streaming (a
   * reload, another device or tab) whose turn carries a heartbeat
   * (`MessageOut.retry.heartbeat_age_ms` / `running`, both decided by the
   * server). Drives the bubble's "Still working on another device or tab —
   * last seen alive 20 s ago" / "This answer stopped — last seen alive 14
   * min ago" line. Never set on a turn this client streams.
   */
  lastSeenAlive?: LastSeenAlive;
  /**
   * How many characters of the streamed answer this client
   * has taken from `text_chunk` frames (since the turn began or its last
   * `stream_reset`). A chunk is appended only when its `offset` equals this, so
   * a client that joined mid-answer shows no fragment.
   */
  streamedChars?: number;
  /**
   * Chunks of a followed turn that start past the text it has (they
   * arrived before the `turn_state` snapshot that covers what lies between);
   * appended as the text reaches them. See `streamedText.ts`.
   */
  heldChunks?: { offset: number; content: string }[];
  /**
   * The model's automatic recovery during this turn, from the
   * always-sent `recovery` frame (or the stored trace on reload): the last
   * one seen. Drives the bubble's "Model busy — retrying…" / "Switched to
   * the backup model" line, whatever the Detailed view setting.
   */
  recovery?: "retrying" | "fallback";
  /**
   * The backup model the turn switched to, by its
   * display name: from the `recovery` frame's `model_name` (the server sends
   * it only when the turn's trace streams — Detailed view on, or the debug
   * grant), or, on reload, from the stored `llm_fallback` row. The bubble
   * shows it — "Switched to the backup model (<name>)" — only while details
   * are shown.
   */
  recoveryModel?: string;
  /**
   * The retry the model is waiting for, from the latest
   * `recovery` `llm_retrying` frame: drives the bubble's "Model busy —
   * retrying in 1 min 20 s" countdown. A later frame replaces it; streamed
   * text marks it `ended` (the countdown stops, the line holds still); a
   * switch to a backup or the turn ending clears it. Never set on reload —
   * a finished turn keeps only the quiet note.
   */
  retryWait?: RetryWait;
  /**
   * The answer dropped mid-stream and is being written again,
   * once, by the persona's (or skill's) backup model or the same model: set
   * by the turn's `stream_reset` frame, which also discards the streamed
   * text so the regenerated answer never follows the partial one.
   */
  regenerating?: "backup" | "same";
  /** Why it is regenerated (the `stream_reset` frame's `reason`). */
  regenerationReason?: "connection_dropped" | "model_error";
  /**
   * The "Continue?" prompt the bubble shows while the turn waits
   * at its soft tool-call limit. Absent when there is none.
   */
  toolLimitPrompt?: ToolLimitPrompt;
  /**
   * The `ask_user` question the turn waits on (a card in the
   * bubble). Absent when there is none.
   */
  userChoicePrompt?: UserChoicePrompt;
  /**
   * The tool call the turn waits to have approved (a card in the
   * bubble). Absent when there is none.
   */
  toolConfirmPrompt?: ToolConfirmPrompt;
  /**
   * The questions the assistant asked during this turn and how they
   * ended, oldest first: collapsed cards above the answer. Empty or absent for
   * almost every turn.
   */
  userChoices?: UserChoiceCard[];
  /**
   * The secrets still held for this answer, under the text in a reveal
   * box (ids and labels; never a value). Empty or absent for almost every turn.
   */
  secrets?: TurnSecret[];
  /**
   * A reveal box was here and its secrets are gone (dismissed or past
   * their 24 hours): "Secret no longer available — rotate it on the Automations screen."
   */
  secretsUnavailable?: boolean;
  /**
   * The turn is PAUSED on the server (it holds no task,
   * slot or connection): `tool_limit` waits for the answer to the soft-limit
   * question (`toolLimitPrompt`), `desktop` for the CollHive desktop app ("Needs
   * your desktop — open the CollHive desktop app to continue"; Stop only),
   * `user_choice` for the answer to an `ask_user` question
   * (`userChoicePrompt`). Set by the `turn_state` frame or the stored
   * `active_turn`; cleared when the turn goes on or ends.
   */
  pausedFor?: "tool_limit" | "desktop" | "user_choice" | "tool_confirm";
  /**
   * The sandbox starts this turn is waiting on or that
   * failed, one per environment, from the `environment_status` frames. Live
   * state only: cleared when the turn ends, never stored, so a reload shows
   * nothing. Absent (or empty) when none.
   */
  environmentStarts?: EnvironmentStart[];
  /**
   * The tool calls of this turn that may show a live view, from the `tool_live` frames.
   * Live state only: a call's entry goes when the call ends (its trace row, or the end of
   * the view itself) and every entry when the turn ends; never stored, never replayed on
   * a resync, so a reload during a call shows none.
   */
  liveViews?: ToolLive[];
  /** The skill this turn invoked (`/` picker); a retry re-sends it. */
  skillId?: string | null;
  /**
   * The answer ended on the model's output limit and is kept as
   * the (partial) text: the bubble shows "This answer was cut off — …" with
   * Continue and ↻ Retry on the latest turn. From the `response` frame's
   * `cut_off` or `MessageOut.cut_off`; cleared by a Continue that ends
   * normally.
   */
  cutOff?: boolean;
  /**
   * The model names, tokens and estimated cost of this
   * answer, as the server sent them (`response` frame / `MessageOut.usage`).
   * Present ONLY when one of the user's Show-usage boxes (or the DEBUG grant)
   * lets them see something; each part is absent unless its box (Model,
   * Tokens, Cost) is on. Never derived on the client.
   */
  usage?: UsageOut;
  /**
   * The Answer check of this answer, as the server read it with the conversation
   * (`MessageOut.answer_check`): `null` when the answer offers none. `undefined` on a turn
   * streamed in this session, whose state the bubble reads once with `readAnswerCheck`.
   */
  answerCheck?: AnswerCheckOut | null;
  /**
   * Why the answer was cut off: `length` (the model's output
   * limit; Continue is offered) or `context_window` (the conversation filled
   * the model's context; ↻ Retry only). From `cut_off_reason`.
   */
  cutOffReason?: "length" | "context_window" | "stopped";
  /**
   * The run that wrote this answer replaced some earlier tool
   * results with stubs to make room: the bubble shows one quiet line under it.
   * From the `response` frame's `tool_results_compacted` or
   * `MessageOut.tool_results_compacted` (so it survives a reload); never
   * derived from trace rows.
   */
  toolResultsCompacted?: boolean;
  /**
   * The employee stopped this turn while a call ran in a workspace sandbox with background
   * processes, and the runner restarted them: a stopped turn shows one quiet line. From the
   * `error` / `response` frame's `workspace_daemons_restarted` or
   * `MessageRetryOut.workspace_daemons_restarted` (so it survives a reload); never derived.
   */
  workspaceDaemonsRestarted?: boolean;
  /**
   * The stored prompt / answer of this turn could not be decrypted
   * (`MessageOut.unreadable`; its text is empty): the bubble shows one quiet
   * "This message can't be read." line instead. Never derived on the client.
   */
  userUnreadable?: boolean;
  responseUnreadable?: boolean;
  /**
   * The stored assistant message's id (`response` frame's
   * `message_id`, `MessageOut.id` on reload): what Continue names in
   * `continue_of`.
   */
  messageId?: string | null;
  /**
   * A Continue is streaming into this turn: the text it started
   * from. The turn is `pending` meanwhile; `stream_reset` and a failure fall
   * back to this text, never to an empty bubble.
   */
  continuing?: { base: string };
  /** Why the last Continue failed (the `error` frame's detail), shown in the bubble. */
  continueError?: string;
  /**
   * The turn is `pending` but not running yet: the server holds
   * it in its queue. `starting` (the server has not said why, or a reload
   * knows only that it is queued), `capacity` (every slot of the server is
   * taken), `user_limit` (the user's other conversations fill their limit) or
   * `no_runner` (no chat runner is alive: the prompt stays queued until one
   * starts). The bubble says "Waiting to start…" (or "Waiting for your other
   * conversations to finish", or "Waiting for the server to start your
   * turn"). Cleared when the turn starts.
   */
  waiting?: "starting" | "capacity" | "user_limit" | "no_runner";
  /**
   * What the running turn is doing now (the always-sent `progress`
   * frame): the compact bubble's "Using Gmail…" line. Live state only -
   * cleared when answer text streams, on `stream_reset` and when the turn
   * ends; restored from the `turn_state` frame on a reload.
   */
  progress?: TurnProgress;
  /**
   * The user pressed Stop between or during tool calls (the
   * `error` frame's code `stopped`, or its stored reply on reload): the turn
   * ended without a failure, so the note is neutral, not an error. Retry, and
   * Continue (`canResume`) when tool calls were kept.
   */
  stopped?: boolean;
  /**
   * This client follows a turn another tab, device or an earlier
   * page of this one started (a reload or a reconnect): it did not send it,
   * so it asks the server what became of it when the server says it is over.
   */
  attached?: boolean;
  /**
   * This turn is a ↻ Retry of the turn above it: same prompt,
   * so no user bubble is drawn again; the failed turn above stays as the
   * record.
   */
  isRetry?: boolean;
  /**
   * This turn is a later persona's step of a chained turn (1 = the second persona to
   * answer the prompt): its own bubble under the same prompt, so no user bubble is drawn
   * again. Not a retry: the turn above it is a finished answer, not a failure.
   */
  chainStep?: number;
  /**
   * Older messages were first summarised at this turn's prompt:
   * the thread draws "Earlier messages were summarised to keep this
   * conversation going" (with "Show summary") right after the prompt. Set once
   * per conversation: from `MessageOut.summary_note` on reload, from the
   * `summarised` frame's `first` live. Later updates are not drawn again.
   */
  summaryNote?: boolean;
};

export type SystemNote = {
  id: string;
  kind: "title_generated";
  content: string;
  insertAfterTurnId: string | null;
};

/**
 * What the failed run's delivery-thread message carries (`Turn.runRetry`,
 * from `MessageOut.run_retry`): the ids the two calls need, what is offered,
 * and the writes the run already made (Retry asks first when any).
 */
export interface RunRetryInfo {
  automationId: string;
  runId: string;
  canRetry: boolean;
  canContinue: boolean;
  /** The writes the run made; `null`: it wrote but they cannot be named. */
  wroteTools: string[] | null;
}
