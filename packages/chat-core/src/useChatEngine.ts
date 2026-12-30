import type { ChatConnection, OAuthConsentOutcome } from "@collhive/api-client";
import { ApiError, createClient, finishOAuthConsent } from "@collhive/api-client";
import type {
  ActiveTurnOut,
  ConsultFrame,
  ConversationActivity,
  ConversationDraftOut,
  ConversationPersonaChip,
  DetailedViewMode,
  EnvironmentStatusFrame,
  LlmFallbackPayload,
  MeResponse,
  MessageOut,
  PersonaConsultedPayload,
  RoutedFrame,
  RoutedPayload,
  SaveAsSuggestionOut,
  SecretItemOut,
  ToolLiveFrame,
  TraceEventFrame,
  TraceEventOut,
  UsageOut,
  UserChoiceOut,
} from "@collhive/types";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useAdapter } from "./adapter";
import {
  type AttachableFile,
  isModelReadableType,
  maxBytesFor,
  NO_SANDBOX_FILES,
  NOT_ACCEPTED_WITHOUT_ENVIRONMENT,
  type SandboxFilePolicy,
  UPLOAD_429_RETRY_DELAYS_MS,
  uploadFailure,
  validateAttachableFiles,
} from "./attachmentFiles";
import { isUserChannelFrame, type UserChannelFrame } from "./conversationActivity";
import {
  clearConversationCache,
  setCachedDraft,
  setConversationCacheUser,
} from "./conversationCache";
import { confirmToPrompt } from "./dashboardModel";
import { progressFromWire } from "./describeProgress";
import {
  DRAFT_DISCARD_FAILED,
  DRAFT_DISCARDED_ANNOUNCEMENT,
  DRAFT_RESTORED_ANNOUNCEMENT,
  DRAFT_SAVE_FAILED,
  DRAFT_SAVED_ANNOUNCEMENT,
  DRAFT_UNDO_FAILED,
  DRAFT_UNDO_SECONDS,
} from "./draft";
import { applyEnvironmentStatus } from "./environmentStatus";
import { newId } from "./id";
import { forgetLastConversation } from "./lastConversation";
import { subscribeAppFocus, TURN_SILENCE_CHECK_MS, TURN_SILENCE_REREAD_MS } from "./lastSeenAlive";
import {
  clearComposerTexts,
  clearSetting,
  getComposerText,
  getSetting,
  setComposerText,
  setComposerUser,
  setSetting,
} from "./localUserSettings";
import { canContinue, canResumeTurn, canStopTurns, STOPPED_TURN_DETAIL } from "./retry";
import { runWroteTools } from "./runRedo";
import type { InvokedSkill } from "./skillInvocation";
import { takeChunk, takeSnapshot } from "./streamedText";
import { applyToolLive, endToolLive, LIVE_VIEW_END_EVENTS, markToolLiveEnding } from "./toolLive";
import { anyTurnInFlight, isTurnInFlight, sendingBlocked } from "./turnInFlight";
import type {
  ConsentStatus,
  ConsultMarker,
  CredentialStatus,
  PendingAttachment,
  Persona,
  RetryWait,
  SaveAsSuggestion,
  ToolConfirmPrompt,
  Turn,
  TurnFile,
  TurnProgress,
  TurnSecret,
  UserChoiceCard,
  UserChoicePrompt,
} from "./types";
import { useMessages } from "./useMessages";
import { toUserChoiceCard } from "./userChoice";

interface ChatEngineOpts {
  initialDisplayName?: string;
  initialWelcomeMessage?: string | null;
  conversationId?: string | null;
  onConversationCreated?: (id: string) => void;
  onTurnComplete?: () => void;
  /** The turn's closing frame (`response`, `error`, `needs_consent` or
   * `needs_credential`) says its built-in skill
   * tools changed the caller's personal skills: refetch the
   * Skills lists (the persona card, the `/` picker) — no reload, no chip. */
  onSkillsChanged?: () => void;
  /** A frame of the user channel: the sidebar's dots
   * and conversation changes, sent by the server to every chat socket of the
   * user whichever conversation it shows. Never touches the open turn. */
  onUserChannelFrame?: (frame: UserChannelFrame) => void;
  /** Frames may have been missed: the server's bus
   * connection dropped and came back, or a frame arrived out of sequence. The
   * engine re-reads the open conversation itself; this is for the caller to
   * re-read what it owns - the conversation list and its dots. */
  onResync?: () => void;
}

function resolveDetailedView(mode: DetailedViewMode): boolean {
  if (mode === "locked_on") return true;
  if (mode === "locked_off") return false;
  const stored = getSetting("detailedView");
  if (stored !== undefined) return stored;
  return mode === "default_on";
}

/**
 * The one `consult_persona` marker-reduction rule
 * — shared by the LIVE `consult`-frame handler (one event at a
 * time, against the turn's current `t.consult`) and `hydrateTurns` (folded
 * over a whole turn's persisted `persona_consulted` events at once on
 * reload), so the two can't drift apart into two different answers for the
 * same event stream.
 *
 * A `"started"` event always (re)creates the marker. A terminal event
 * updates it in place ONLY when it targets the SAME persona (+ skill, on a
 * older row — a consult targets a persona and
 * `target_skill_id` is null) as the current marker AND that
 * marker is still `"started"` — otherwise it's either a
 * guard-refused FIRST attempt (no marker exists yet — nothing to do) or a
 * refused SECOND attempt whose own completed marker must not be
 * overwritten (the second attempt need not
 * name a DIFFERENT persona from the one already completed — the backend's
 * own pinned sequence,
 * `test_consult_second_attempt_in_one_turn_refused`, is the SAME persona
 * twice, `started(X) → success(X) → limit(X)`; the target-match conjunct
 * alone doesn't cover that case, only the `status === "started"` conjunct
 * does — see `ConsultMarker`'s own docstring in `types.ts` for the full
 * rationale).
 */
function applyConsultEvent(
  marker: ConsultMarker | undefined,
  cp: Pick<
    PersonaConsultedPayload,
    "target_persona_id" | "target_persona_name" | "target_skill_id" | "status" | "tool_calls"
  >,
  splitAtOnStart: number
): ConsultMarker | undefined {
  if (cp.status === "started") {
    return {
      personaName: cp.target_persona_name,
      personaId: cp.target_persona_id,
      skillId: cp.target_skill_id ?? null,
      status: "started",
      toolCalls: 0,
      splitAt: splitAtOnStart,
    };
  }
  if (
    marker &&
    marker.personaId === cp.target_persona_id &&
    marker.skillId === (cp.target_skill_id ?? null) &&
    marker.status === "started"
  ) {
    return { ...marker, status: cp.status, toolCalls: cp.tool_calls ?? 0 };
  }
  return marker;
}

/**
 * Builds `Turn.persona` from a `group_routed` event's payload (`RoutedPayload`)
 * — shared by the live `"routed"` WS-frame handler and `hydrateTurns`'s fold
 * over the persisted `group_routed` trace event, so a reloaded turn shows the
 * same pill a live turn showed (`applyConsultEvent` above is the
 * same shared-fold shape for `persona_consulted`/`Turn.consult`).
 * The payload names the answering PERSONA directly (name + icon).
 */
function personaFromRouted(rp: Pick<RoutedPayload, "persona_name" | "persona_icon_url">): Persona {
  return {
    name: rp.persona_name,
    iconUrl: rp.persona_icon_url ?? null,
    description: null,
  };
}

/** Detail shown on a reloaded prompt that never got a reply. */
const NO_REPLY_DETAIL = "No answer was received for this message.";

/** The most chunks kept for a followed turn that is not built yet. */
const MAX_EARLY_CHUNKS = 2000;

/**
 * One hydrated turn from a stored prompt and one of its replies.
 *
 * A delivery thread's own delivered message has no preceding user message
 * in THIS conversation (`_deliver_message`
 * persists it with no matching `user` row), so *userMsg* may be `null`: the
 * turn then has `userText: ""` and MessageBubble draws no user bubble.
 * `consult` and `persona` are
 * rebuilt from the persisted trace events with the same reducers the live
 * frames use; a conversation fetch always returns every trace event, so
 * there is no detailed-view gating here.
 */
function hydratedTurn(
  userMsg: MessageOut | null,
  assistantMsg: MessageOut | null,
  isRetry: boolean,
  chainStep?: number
): Turn {
  const isError = assistantMsg?.is_error === true;
  const events = assistantMsg?.trace_events ?? [];
  const consult = events
    .filter((e) => e.event_type === "persona_consulted")
    .reduce<ConsultMarker | undefined>(
      (marker, e) => applyConsultEvent(marker, e.payload as unknown as PersonaConsultedPayload, 0),
      undefined
    );
  const routed = events.filter((e) => e.event_type === "group_routed");
  // A copied answer (a branch) has no trace rows: the server names its persona on the message.
  const copiedPersona = assistantMsg?.persona
    ? {
        name: assistantMsg.persona.name,
        iconUrl: assistantMsg.persona.icon_url ?? null,
        description: null,
      }
    : null;
  const persona = routed.reduce<Persona | null>(
    (_prev, e) => personaFromRouted(e.payload as unknown as RoutedPayload),
    copiedPersona
  );
  // The invoked skill (a ↻ Retry re-sends it) and the model's
  // automatic recovery, both from the stored trace.
  const routedPayload = routed.length
    ? (routed[routed.length - 1].payload as unknown as RoutedPayload)
    : null;
  const skillId =
    routedPayload?.reason === "skill_invoked" ? (routedPayload.skill_id ?? null) : null;
  const recovery = events.reduce<Turn["recovery"]>(
    (last, e) =>
      e.event_type === "llm_fallback"
        ? "fallback"
        : e.event_type === "llm_retrying"
          ? "retrying"
          : last,
    undefined
  );
  // The backup the turn last switched to, named as
  // the live `recovery` frame names it (its display name). Kept whatever the
  // view — the stored row is in `traceEvents` anyway; the bubble shows the
  // name only while details are shown.
  const recoveryModel = events.reduce<string | undefined>((last, e) => {
    if (e.event_type !== "llm_fallback") return last;
    const fp = (e.payload ?? {}) as unknown as LlmFallbackPayload;
    return fp.to_model_display_name ?? fp.to_model ?? undefined;
  }, undefined);
  // An answer regenerated after it dropped mid-stream — the
  // quiet note, from the stored `llm_stream_regenerated` row.
  const regenerated = events.find((e) => e.event_type === "llm_stream_regenerated");
  const regenPayload = (regenerated?.payload ?? {}) as { model?: string; reason?: string };
  return {
    // A retry's or a chained step's turn is keyed by its own reply; the first by the prompt.
    id: `history-${(isRetry || chainStep ? assistantMsg : (userMsg ?? assistantMsg))?.sequence}`,
    userText: userMsg?.content ?? "",
    traceEvents: events.map(
      (e: TraceEventOut): TraceEventFrame => ({
        type: "trace_event",
        event_type: e.event_type,
        sequence: e.sequence,
        actor: e.actor,
        payload: (e.payload ?? {}) as Record<string, unknown>,
        // The stored row's own instant.
        ts: e.ts,
      })
    ),
    responseText: isError ? "" : (assistantMsg?.content ?? ""),
    errorDetail: isError
      ? assistantMsg?.unreadable
        ? "An error occurred."
        : (assistantMsg?.content ?? "An error occurred.")
      : null,
    userUnreadable: userMsg?.unreadable === true ? true : undefined,
    responseUnreadable: assistantMsg?.unreadable === true && !isError ? true : undefined,
    status: isError ? "error" : "done",
    persona,
    consult,
    consentState: null,
    credentialState: null,
    isClarification: assistantMsg?.is_clarification === true,
    toolImages:
      assistantMsg?.images && assistantMsg.images.length > 0
        ? assistantMsg.images.map((im) => ({ data: im.data, media_type: im.media_type }))
        : undefined,
    files: toTurnFiles(assistantMsg?.files),
    suggestedPrompt: isError ? undefined : (assistantMsg?.suggested_prompt ?? undefined),
    saveAsSuggestion: isError ? undefined : toSaveAs(assistantMsg?.save_as_suggestion),
    // The questions the assistant asked during this turn, collapsed.
    userChoices:
      !isError && assistantMsg?.user_choices && assistantMsg.user_choices.length > 0
        ? assistantMsg.user_choices.map(toUserChoiceCard)
        : undefined,
    // The reveal box under the answer (ids and labels; never a value).
    // (An error reply carries them too: secrets minted before the turn failed or stopped.)
    secrets: toTurnSecrets(assistantMsg?.secrets),
    secretsUnavailable: assistantMsg?.secrets_unavailable === true ? true : undefined,
    // An answer kept as the text it reached when the model hit its limit.
    // An unreadable cut-off answer stays cut off (↻ Retry follows the normal rule);
    // only Continue is withheld from it (`canContinue`).
    cutOff: !isError && assistantMsg?.cut_off === true ? true : undefined,
    cutOffReason:
      !isError && assistantMsg?.cut_off === true
        ? (assistantMsg.cut_off_reason ?? "length")
        : undefined,
    // The quiet note, kept on the stored answer.
    toolResultsCompacted:
      !isError && assistantMsg?.tool_results_compacted === true ? true : undefined,
    usage: !isError ? (assistantMsg?.usage ?? undefined) : undefined,
    // An error reply offers no check: null, so a reload never reads it.
    answerCheck: assistantMsg ? (isError ? null : (assistantMsg.answer_check ?? null)) : undefined,
    messageId: assistantMsg?.id ?? null,
    userFiles: toTurnFiles(userMsg?.files),
    userAttachments:
      userMsg?.images && userMsg.images.length > 0
        ? userMsg.images.map((im) => ({
            id: im.id ?? null,
            data: im.data,
            media_type: im.media_type,
            filename: im.filename ?? null,
          }))
        : undefined,
    automationRunId: userMsg?.automation_run_id ?? assistantMsg?.automation_run_id ?? null,
    runRetry: assistantMsg?.run_retry
      ? {
          automationId: assistantMsg.run_retry.automation_id,
          runId: assistantMsg.run_retry.run_id,
          canRetry: assistantMsg.run_retry.can_retry === true,
          canContinue: assistantMsg.run_retry.can_continue === true,
          wroteTools: runWroteTools(
            assistantMsg.run_retry.wrote,
            assistantMsg.run_retry.wrote_tools ?? undefined
          ),
        }
      : undefined,
    createdAt: (userMsg ?? assistantMsg)?.created_at,
    userMessageId: userMsg?.id ?? null,
    skillId,
    recovery,
    recoveryModel,
    regenerating: regenerated ? (regenPayload.model === "backup" ? "backup" : "same") : undefined,
    regenerationReason: regenerated
      ? regenPayload.reason === "model_error"
        ? "model_error"
        : "connection_dropped"
      : undefined,
    isRetry,
    chainStep,
    summaryNote: !isRetry && !chainStep && userMsg?.summary_note === true ? true : undefined,
  };
}

/**
 * Stored messages → turns (`hydrateTurns`).
 *
 * A prompt's replies after the first — a failed
 * attempt's error reply, then a ↻ Retry's answer — are grouped under it,
 * as the live session shows them: the first reply's turn carries the user
 * bubble, each later one is an `isRetry` turn under the same prompt (an
 * interactive prompt only; an automation run's messages keep one turn
 * each).
 *
 * ↻ Retry on reload is the SERVER's decision (`MessageOut.retry`, set on
 * the latest user message by the rule a `retry_of` is enforced with): when
 * `allowed`, the prompt's last turn offers it, warning with the server's
 * `wrote_tools` (`null`: a generic warning); a prompt with no reply reads
 * "No answer was received…". When the server says it is `running`
 * (another connection), its turn shows a neutral "still working" note and
 * no Retry. The client never guesses either.
 *
 * A prompt whose latest attempt carries a heartbeat and no
 * recorded outcome (`retry.heartbeat_age_ms`) gets `lastSeenAlive` —
 * still `running` elsewhere (no Retry), or stopped (Retry, from `allowed`)
 * — read at *now* (this client's clock, used only to tick the age on from
 * the read). When that attempt is a ↻ Retry of a prompt that already has
 * an error reply, it gets its own `isRetry` turn under the prompt.
 */
/** Stored file metadata (`MessageOut.files`) -> the turn's downloadable files. */
function toTurnFiles(files: MessageOut["files"]): TurnFile[] | undefined {
  if (!files || files.length === 0) return undefined;
  return files.map((f) => ({
    id: f.id,
    filename: f.filename ?? "file",
    media_type: f.media_type,
    byte_size: f.byte_size,
  }));
}

/** The save-as chip from a stored message or a `response` frame. */
function toSaveAs(item: SaveAsSuggestionOut | null | undefined): SaveAsSuggestion | undefined {
  return item ? { kind: item.kind, request: item.request } : undefined;
}

/** The reveal box's items: ids, labels and details, never a value. */
function toTurnSecrets(items: SecretItemOut[] | undefined): TurnSecret[] | undefined {
  if (!items || items.length === 0) return undefined;
  return items.map((i) => ({
    id: i.id,
    label: i.label,
    url: i.url ?? null,
    authMode: i.auth_mode ?? null,
    signatureHeader: i.signature_header ?? null,
  }));
}

/** *cards* without the optimistic answers (those of *requestId* only, when given). */
function dropPendingChoice(
  cards: UserChoiceCard[] | undefined,
  requestId?: string
): UserChoiceCard[] | undefined {
  if (!cards) return cards;
  const kept = cards.filter(
    (c) =>
      c.pendingRequestId === undefined ||
      (requestId !== undefined && c.pendingRequestId !== requestId)
  );
  return kept.length === cards.length ? cards : kept.length > 0 ? kept : undefined;
}

/**
 * The server is running (or has queued) a turn for the open
 * conversation (`ConversationDetail.active_turn`): its last turn is live
 * again - `pending`, "Waiting to start…" or "Working…" - and the frames
 * the engine now receives (it sends `watch`) finish it. A new prompt turns the
 * prompt's own turn live; a ↻ Retry / Continue of a failed prompt adds its
 * attempt under it; a Continue of a cut-off answer reopens that answer.
 */
function adoptActiveTurn(
  turns: Turn[],
  latestUser: { turnIndex: number; msg: MessageOut; replied: boolean } | null,
  active: ActiveTurnOut
): void {
  const waiting: Turn["waiting"] =
    active.status !== "queued"
      ? undefined
      : active.wait_reason === "capacity" ||
          active.wait_reason === "user_limit" ||
          active.wait_reason === "no_runner"
        ? active.wait_reason
        : "starting";
  // A PAUSED turn holds no task on the server - it waits
  // for the employee's answer to the soft-limit question (stored with the
  // turn, so it is shown again after a reload or a restart) or for the desktop.
  const pausedFor: Turn["pausedFor"] =
    active.status === "paused" &&
    (active.wait_reason === "tool_limit" ||
      active.wait_reason === "desktop" ||
      active.wait_reason === "user_choice" ||
      active.wait_reason === "tool_confirm")
      ? active.wait_reason
      : undefined;
  const question = active.status === "paused" ? active.question : null;
  // The `ask_user` card of a paused turn, stored with it - shown
  // again after a reload, or on another device of the same user.
  const choice = active.status === "paused" ? active.choice : null;
  const userChoicePrompt: Turn["userChoicePrompt"] = choice
    ? {
        requestId: choice.request_id,
        question: choice.question,
        options: choice.options.map((o) => ({
          label: o.label,
          description: o.description ?? null,
        })),
        multiple: choice.multiple === true,
        allowOther: choice.allow_other !== false,
        ...(choice.secret
          ? {
              secret: {
                label: choice.secret.label,
                tool: choice.secret.tool,
                origin: choice.secret.origin ?? null,
              },
            }
          : {}),
      }
    : undefined;
  // The tool card of a paused turn, stored with it.
  const confirm = active.status === "paused" ? active.confirm : null;
  const toolConfirmPrompt: Turn["toolConfirmPrompt"] = confirm
    ? confirmToPrompt(confirm)
    : undefined;
  const toolLimitPrompt: Turn["toolLimitPrompt"] = question
    ? {
        requestId: question.request_id,
        callsMade: question.calls_made,
        softLimit: question.soft_limit ?? question.calls_made,
        hardLimit: question.hard_limit ?? null,
      }
    : undefined;
  const live = (t: Turn): Turn => ({
    ...t,
    id: active.turn_id ?? t.id,
    status: "pending",
    errorDetail: null,
    responseText: "",
    waiting,
    pausedFor,
    toolLimitPrompt,
    userChoicePrompt,
    toolConfirmPrompt,
    userChoices: undefined,
    secrets: undefined,
    secretsUnavailable: undefined,
    attached: true,
    stillRunning: undefined,
    lastSeenAlive: undefined,
    retryable: undefined,
    canResume: undefined,
    stopped: undefined,
    cutOff: undefined,
    cutOffReason: undefined,
    suggestedPrompt: undefined,
    saveAsSuggestion: undefined,
    toolImages: undefined,
    files: undefined,
  });
  const last = turns[turns.length - 1];
  if (!last) return;
  if (!active.user_message_id) {
    // A Continue of a cut-off answer: that answer is being finished.
    if (last.cutOff) {
      turns[turns.length - 1] = {
        ...last,
        id: active.turn_id ?? last.id,
        status: "pending",
        continuing: { base: last.responseText },
        waiting,
        pausedFor,
        toolLimitPrompt,
        userChoicePrompt,
        toolConfirmPrompt,
        attached: true,
        cutOff: undefined,
        cutOffReason: undefined,
        suggestedPrompt: undefined,
        saveAsSuggestion: undefined,
      };
    }
    return;
  }
  if (!latestUser || latestUser.msg.id !== active.user_message_id) return;
  if (!latestUser.replied) {
    turns[latestUser.turnIndex] = live(turns[latestUser.turnIndex]);
    return;
  }
  // Answered already, the last reply a finished answer: the running attempt is the next
  // persona's step of a chained turn (a retry only follows a failed or cut-off reply) -
  // or the attempt that wrote that answer, not yet ended (below).
  if (!last.errorDetail && !last.cutOff && last.status === "done") {
    const step = (last.chainStep ?? 0) + 1;
    // The server reports a turn running until its process has stored the attempt's end, a
    // moment AFTER the answer is stored. An attempt still on the step of that answer is
    // finishing, not starting a step of its own: drawing it live would show the answer twice
    // (the runner's text snapshot fills it). Only an attempt past that step is a new bubble.
    // A PAUSED turn holds no task, so it is never the attempt that wrote the answer on
    // screen: it is drawn (its question or card and Stop), whatever step it names.
    if (active.status !== "paused" && (active.chain_step ?? 0) < step) return;
    turns.push(
      live({
        ...hydratedTurn(latestUser.msg, null, false, step),
        id: `history-${latestUser.msg.sequence}-step-${step}`,
      })
    );
    return;
  }
  turns.push(
    live({
      ...hydratedTurn(latestUser.msg, null, true),
      id: `history-${latestUser.msg.sequence}-attempt`,
    })
  );
}

export function buildHydratedTurns(
  messages: MessageOut[],
  now: number = Date.now(),
  active?: ActiveTurnOut | null
): Turn[] {
  const turns: Turn[] = [];
  let latestUser: { turnIndex: number; msg: MessageOut; replied: boolean } | null = null;
  let i = 0;
  while (i < messages.length) {
    const raw = messages[i];
    if (raw?.role !== "user" && raw?.role !== "assistant") {
      i++;
      continue;
    }
    if (raw.role === "assistant") {
      // A delivery thread's delivered message (no user message before it).
      turns.push(hydratedTurn(null, raw, false));
      i++;
      continue;
    }
    const userMsg = raw;
    const first = messages[i + 1]?.role === "assistant" ? messages[i + 1] : null;
    turns.push(hydratedTurn(userMsg, first, false));
    i += first ? 2 : 1;
    // Later replies to the same interactive prompt: a persona's step of a chained turn when
    // its step is past every one seen so far (the next persona answering), else a retry of
    // the step it repeats.
    let highestStep = first?.chain_step ?? 0;
    while (
      userMsg.automation_run_id == null &&
      messages[i]?.role === "assistant" &&
      messages[i]?.automation_run_id == null
    ) {
      const step = messages[i].chain_step ?? 0;
      if (
        step > 0 &&
        messages[i].content === "" &&
        !messages[i].is_error &&
        !messages[i].unreadable
      ) {
        // A step the router ended after a Retry: stored only to end the Retry, no bubble.
        i++;
        continue;
      }
      if (step > highestStep) {
        highestStep = step;
        turns.push(hydratedTurn(userMsg, messages[i], false, step));
      } else {
        turns.push(hydratedTurn(userMsg, messages[i], true));
      }
      i++;
    }
    latestUser = { turnIndex: turns.length - 1, msg: userMsg, replied: first !== null };
  }
  if (active) {
    adoptActiveTurn(turns, latestUser, active);
    if (turns.some((t) => t.attached && t.status === "pending")) return turns;
  }
  const retry = latestUser?.msg.retry;
  if (latestUser && retry) {
    const lastSeenAlive =
      retry.heartbeat_age_ms != null
        ? { running: retry.running === true, ageMs: retry.heartbeat_age_ms, readAt: now }
        : undefined;
    let index = latestUser.turnIndex;
    if (lastSeenAlive && latestUser.replied) {
      // A later attempt of an answered-with-an-error
      // prompt (a ↻ Retry elsewhere) has no reply yet — its own turn under
      // the prompt, as the live session shows a retry.
      index += 1;
      turns.splice(index, 0, {
        ...hydratedTurn(latestUser.msg, null, true),
        id: `history-${latestUser.msg.sequence}-attempt`,
      });
    }
    const t = turns[index];
    if (retry.allowed && t.cutOff) {
      // A cut-off answer is not a failure — it keeps its text and
      // note; the server's word is that the prompt may be re-run.
      turns[index] = {
        ...t,
        retryable: true,
        workspaceDaemonsRestarted:
          t.cutOffReason === "stopped" && retry.workspace_daemons_restarted === true
            ? true
            : undefined,
        wroteTools: retry.wrote_tools ?? null,
        skillId: retry.skill_id ?? t.skillId ?? null,
      };
    } else if (retry.allowed) {
      turns[index] = {
        ...t,
        status: "error",
        errorDetail: t.errorDetail ?? NO_REPLY_DETAIL,
        retryable: true,
        // The server kept the failed attempt's tool calls.
        canResume: retry.can_continue === true,
        // The server says the user stopped it (the latest attempt's
        // recorded code), so the line is a neutral note, not an error.
        stopped: retry.last_error_code === "stopped" ? true : undefined,
        workspaceDaemonsRestarted:
          retry.last_error_code === "stopped" && retry.workspace_daemons_restarted === true
            ? true
            : undefined,
        wroteTools: retry.wrote_tools ?? null,
        // The invoked `/` skill of the latest attempt, from the server — a
        // pause or a dropped connection stores no reply, so the reply's
        // trace cannot give it.
        skillId: retry.skill_id ?? t.skillId ?? null,
        lastSeenAlive,
      };
    } else if (retry.running && (!latestUser.replied || lastSeenAlive)) {
      turns[index] = { ...t, stillRunning: true, lastSeenAlive };
    }
  }
  return turns;
}

export function useChatEngine(onSignOut: () => void | Promise<void>, opts?: ChatEngineOpts) {
  const adapter = useAdapter();

  const { turns, setTurns, systemNotes, setSystemNotes } = useMessages();
  // The composer's text. It is kept per conversation in the local user settings
  // (part 1): every change is written under the open conversation's
  // key (New chat has its own), and an effect below loads the key of the
  // conversation that opens. The first client render is always "" - the stored
  // text arrives in that effect, never in a state initialiser (hydration).
  const [inputText, setInputTextState] = useState("");
  const inputTextRef = useRef("");
  /**
   * Set the composer text. It is kept for the open conversation; a caller that
   * is about to leave it passes the conversation (null = New chat) whose entry
   * the new text belongs to, since the open one has not changed yet.
   */
  const setInputText = useCallback((text: string, forConversationId?: string | null) => {
    inputTextRef.current = text;
    setInputTextState(text);
    setComposerText(
      forConversationId === undefined ? conversationIdRef.current : forConversationId,
      text
    );
  }, []);
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  // Persona selection — the "Start a conversation" picker's
  // pending choice, meaningful ONLY until the first turn creates a real
  // conversation server-side. Read by handleSend()/retrySend() on the first
  // send, then cleared the instant `conversation_created` arrives — from
  // that point on, the selection lives server-side in `conversation_personas`
  // and is surfaced back to the UI via `ConversationSummary.personas`/
  // `ConversationDetail.personas`, not this state.
  const [selectedPersonaIds, setSelectedPersonaIds] = useState<string[]>([]);
  // The upload route's first-turn form reads the selection at call time.
  const selectedPersonaIdsRef = useRef<string[]>([]);
  selectedPersonaIdsRef.current = selectedPersonaIds;
  // The composer's files, for code that runs outside a render (a conversation
  // switch), and the bookkeeping of uploads in flight: each
  // chip's AbortController, the chips removed while their upload ran, and the
  // policy the composer last accepted files under.
  const attachmentsRef = useRef<PendingAttachment[]>([]);
  const uploadAbortRef = useRef(new Map<string, AbortController>());
  const removedChipsRef = useRef(new Set<string>());
  const filePolicyRef = useRef<SandboxFilePolicy>(NO_SANDBOX_FILES);
  // Uploads the last send named, until the server's answer shows it took them.
  const sentUploadIdsRef = useRef<string[]>([]);
  // The conversation a `conversation_created` frame just made: the open
  // conversation moving null -> it is not a switch.
  const justCreatedConversationRef = useRef<string | null>(null);
  // Whether the open-conversation change being handled is the one a New-chat
  // send just created. Decided once per change by the text effect below (which
  // consumes `justCreatedConversationRef`), read by the attachments effect.
  const createdTransitionRef = useRef(false);
  // The server-authoritative selection just committed for the LIVE (just
  // created) conversation — populated from the
  // `conversation_created` frame's own `personas` field, not re-derived
  // client-side. Exists because `ChatScreen.tsx` deliberately skips its
  // `ConversationDetail` fetch for as long as that conversation's first turn
  // is still in flight (to avoid clobbering the live turn) — without this,
  // there was no source of the selection to render in that window at all,
  // and the `/` skill picker went empty the instant the conversation was
  // created. Stale values from an earlier live conversation are harmless:
  // callers only read this while their own `conversationId` still matches
  // the one the last `conversation_created` frame reported (see
  // ChatScreen.tsx's `effectiveDetailId`/`conversationCreatedRef` wiring).
  const [conversationPersonas, setConversationPersonas] = useState<ConversationPersonaChip[]>([]);
  // The skill the next send invokes (the `/` picker's
  // chip). Lasts ONE turn: handleSend sends its id and clears it. A retry
  // of that same turn (after an OAuth popup or a credential form) re-sends
  // the same invocation — `lastInvokedSkillIdRef`.
  const [invokedSkill, setInvokedSkill] = useState<InvokedSkill | null>(null);
  const lastInvokedSkillIdRef = useRef<string | null>(null);
  const [detailedView, setDetailedView] = useState(false);
  // Moves whenever a turn summarises older messages, so an open
  // "Show summary" reads the new text.
  const [summaryVersion, setSummaryVersion] = useState(0);
  const [debugView, setDebugView] = useState<boolean>(() => getSetting("debugView") ?? false);
  const [viewMode, setViewMode] = useState<DetailedViewMode>("default_off");
  const [wsStatus, setWsStatus] = useState<"connecting" | "open" | "closed" | "error">(
    "connecting"
  );
  const [disconnectReason, setDisconnectReason] = useState<
    "recoverable" | "auth" | "version" | "other" | null
  >(null);
  const [inputDisabled, setInputDisabled] = useState(false);
  const [appDisplayName, setAppDisplayName] = useState(opts?.initialDisplayName ?? "CollHive");
  const [welcomeMessage, setWelcomeMessage] = useState<string | null>(
    opts?.initialWelcomeMessage ?? null
  );
  const [me, setMe] = useState<MeResponse | null>(null);
  const [readyClient, setReadyClient] = useState<ReturnType<typeof createClient> | null>(null);

  // Refs updated every render so the connection effect closure always reads the
  // latest values without being re-run on every change.
  const adapterRef = useRef(adapter);
  adapterRef.current = adapter;
  const meRef = useRef(me);
  meRef.current = me;
  const onSignOutRef = useRef(onSignOut);
  onSignOutRef.current = onSignOut;
  /** An explicit sign-out forgets the user's kept composer text. A 401 (session expired) does not: it calls the app's onSignOut directly, so the text is there after signing in again. */
  const signOut = useCallback(async () => {
    clearComposerTexts();
    // Nor does the next person on this device get this one's last conversation.
    forgetLastConversation(adapterRef.current, meRef.current?.id ?? null);
    clearConversationCache();
    await onSignOutRef.current();
  }, []);

  const currentTurnIdRef = useRef<string | null>(null);
  // A page reloaded mid-answer follows a turn it has not read yet.
  // The server's live frames can arrive before the conversation is read (no
  // turn to take them: `earlyChunksRef`) and before or after the `turn_state`
  // frame that carries the text written so far (`pendingSnapshotRef`, kept
  // until the turn is built from the read). Both are taken into the followed
  // turn when it is built.
  const earlyChunksRef = useRef<
    { turnId: string | null; offset: number | null; content: string }[]
  >([]);
  const pendingSnapshotRef = useRef<{ turnId: string | null; text: string } | null>(null);
  // The same for what the turn is doing (the `turn_state` frame's
  // `progress`, or a `progress` frame that arrived before the turn was built).
  const pendingProgressRef = useRef<{ turnId: string | null; progress: TurnProgress } | null>(null);
  // Turns (by id) whose `stream_reset` this client has seen since it last sent
  // `watch`: a snapshot of the text taken before the reset can still arrive
  // after it, and must not put the discarded text back.
  const resetSeenRef = useRef<Set<string>>(new Set());
  // Remembers the last active turn ID even after currentTurnIdRef is cleared by the
  // terminal frame, so trace events arriving just after the error/response frame
  // are not silently dropped.
  const lastTurnIdRef = useRef<string | null>(null);
  const connectionRef = useRef<ChatConnection | null>(null);
  const lastOriginalMessageRef = useRef<string | null>(null);
  // The stored user message of the last prompt: the server's
  // `user_message_id` on that turn's `error` / `needs_consent` /
  // `needs_credential` frame. The resend after consent or a credential
  // names it in `retry_of`, so the server re-runs that stored message —
  // its attachments included — instead of storing a second, file-less copy.
  // Cleared by each new send.
  const lastUserMessageIdRef = useRef<string | null>(null);
  // True once this engine's socket has opened once — a later open is a
  // reconnect, which re-reads the open conversation.
  const everOpenedRef = useRef(false);
  // Bumped by every send (handleSend, retrySend, retryTurn): a reconnect
  // re-read that was overtaken by a send is dropped, never applied over the
  // live turn.
  const sendCountRef = useRef(0);
  // The same count as state, for a screen that reacts to the employee sending.
  const [sendCount, setSendCount] = useState(0);
  // The writes the last paused prompt had already dispatched:
  // `wrote_tools` on its `needs_consent` / `needs_credential` frame. When not
  // empty, finishing the consent or the credential does NOT resend the
  // prompt — a resend would run those writes again with no warning. The
  // turn falls to the "Connected to X. Ask again to continue." line instead
  // (a warned Retry is the follow-up there). Cleared by each new send.
  const pauseWroteToolsRef = useRef<string[]>([]);
  const popupCountRef = useRef(0);
  const popupOpenRef = useRef(false);
  const clientRef = useRef<ReturnType<typeof createClient> | null>(null);
  const detailedViewRef = useRef(detailedView);
  const debugViewRef = useRef(debugView);
  // The caller's debug grant (`/api/me`'s `can_debug`). Each
  // chat frame asks for debug only when it is held AND the switch is on
  // (`wantsDebug`), whatever the persisted `debugView` setting says; the
  // request is per turn, so flipping the switch applies to the next message.
  const canDebugRef = useRef(false);
  const turnsRef = useRef<Turn[]>(turns);
  turnsRef.current = turns;
  const viewModeSetRef = useRef(false); // true after init() loads config; guards the persisting effect
  const onFrameRef = useRef<((rawFrame: unknown) => void) | null>(null);
  const activeConnIdRef = useRef(0);
  const attemptsRef = useRef(0);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // The open connection's re-read of the open conversation (set by the
  // connection effect below; null when there is none): the reconnect
  // re-read, a `resync` frame, and the app regaining focus.
  const refetchOpenConversationRef = useRef<(() => Promise<void>) | null>(null);
  // The conversation whose read reported a running turn that was NOT drawn (the attempt
  // that wrote the answer on screen, still finishing): nothing follows it, so its closing
  // `turn_state` `idle` reads the conversation once more.
  const undrawnActiveForRef = useRef<string | null>(null);
  // When the last frame of any kind arrived: a turn
  // this client only follows that goes silent is re-read (its process died).
  const lastFrameAtRef = useRef(Date.now());
  const connectRef = useRef<(() => void) | null>(null);
  // Tracks the current conversation ID; updated on every render and immediately on conversation_created frame.
  const conversationIdRef = useRef<string | null | undefined>(opts?.conversationId);
  const optsRef = useRef(opts);
  optsRef.current = opts;
  conversationIdRef.current = opts?.conversationId;
  attachmentsRef.current = attachments;

  // Files waiting in the composer belong to the conversation they were
  // attached in: moving to another (or to New chat) drops them and deletes
  // them server-side. A conversation the first send just created is not a
  // move.
  const openConversationId = opts?.conversationId ?? null;
  const prevOpenConversationRef = useRef<string | null>(openConversationId);
  // biome-ignore lint/correctness/useExhaustiveDependencies: only a change of the open conversation matters
  useEffect(() => {
    const prev = prevOpenConversationRef.current;
    prevOpenConversationRef.current = openConversationId;
    if (prev === openConversationId) return;
    if (createdTransitionRef.current) return;
    const dropped = attachmentsRef.current;
    if (dropped.length === 0) return;
    discardChips(dropped);
    setAttachments([]);
  }, [openConversationId]);

  // Load the open conversation's kept text when it changes, when the user
  // becomes known, and on mount. A layout effect: client-only (the first render
  // is always the server's empty one), and no frame paints the old text after a
  // switch. The conversation a New-chat send just created is not a move: its
  // text (typed while the turn ran) follows it. That marker is consumed here, on
  // the first change only, so a later New chat -> that conversation is a plain
  // switch.
  const userId = me?.id ?? null;
  const prevTextConversationRef = useRef<string | null | undefined>(undefined);
  // biome-ignore lint/correctness/useExhaustiveDependencies: only a change of the open conversation or the user matters
  useLayoutEffect(() => {
    setComposerUser(userId);
    // The conversation cache belongs to this user alone.
    setConversationCacheUser(userId);
    const prev = prevTextConversationRef.current;
    prevTextConversationRef.current = openConversationId;
    const changed = prev !== undefined && prev !== openConversationId;
    const created =
      changed &&
      prev === null &&
      openConversationId !== null &&
      openConversationId === justCreatedConversationRef.current;
    if (changed) {
      createdTransitionRef.current = created;
      justCreatedConversationRef.current = null;
    }
    if (created) {
      const carried = inputTextRef.current;
      setComposerText(null, "");
      setComposerText(openConversationId, carried);
      return;
    }
    const kept = getComposerText(openConversationId);
    inputTextRef.current = kept;
    setInputTextState(kept);
  }, [openConversationId, userId]);

  // The open conversation's server-saved draft (part 2). It comes
  // from the conversation's read (`syncDraft`, called by the shell for the
  // cached paint and for the fresh read alike), and `saveDraft` / `discardDraft`
  // / a send keep it - and the cached read - in step. State holds the id it
  // belongs to, so a draft is never shown on another conversation.
  const [draftState, setDraftState] = useState<{
    id: string;
    draft: ConversationDraftOut | null;
  } | null>(null);
  const [draftError, setDraftError] = useState<string | null>(null);
  const [draftAnnouncement, setDraftAnnouncement] = useState("");
  // Bumped by a send: a save or discard still in flight when the message went
  // must not bring the pill back.
  // Per conversation (a send in one never cancels another's save or undo).
  const draftEpochsRef = useRef(new Map<string, number>());
  const draftEpochOf = (id: string) => draftEpochsRef.current.get(id) ?? 0;
  // The latest save's number: a save answering after a newer one is ignored.
  const draftSaveSeqRef = useRef(0);
  const draft =
    openConversationId !== null && draftState?.id === openConversationId ? draftState.draft : null;
  // biome-ignore lint/correctness/useExhaustiveDependencies: only a change of the open conversation matters
  useEffect(() => {
    setDraftError(null);
    setDraftAnnouncement("");
    // A conversation switch drops the "Draft discarded" notice: no undo across it.
    clearDiscardedDraft();
    setDraftFocus(null);
  }, [openConversationId]);
  // The "Draft discarded · Undo" notice: the discarded text and the
  // conversation it came from, for DRAFT_UNDO_SECONDS. Only shown on that conversation.
  const [discardedState, setDiscardedState] = useState<{ id: string; text: string } | null>(null);
  const discardedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const discardedDraft =
    openConversationId !== null && discardedState?.id === openConversationId
      ? discardedState
      : null;
  // Mirrors "a notice is up", for the hold/resume calls below.
  const noticeUpRef = useRef(false);
  // Where the shell should move focus (a counter makes a repeat target fire again).
  const [draftFocus, setDraftFocus] = useState<{ target: "pill" | "composer"; n: number } | null>(
    null
  );
  const draftFocusCountRef = useRef(0);
  /** A shell handled (or declined) the focus request: it is single-use. */
  const clearDraftFocus = useCallback(() => setDraftFocus(null), []);
  function requestDraftFocus(target: "pill" | "composer") {
    setDraftFocus({ target, n: ++draftFocusCountRef.current });
  }
  function stopDiscardTimer() {
    if (discardedTimerRef.current !== null) {
      clearTimeout(discardedTimerRef.current);
      discardedTimerRef.current = null;
    }
  }
  function startDiscardTimer() {
    stopDiscardTimer();
    discardedTimerRef.current = setTimeout(() => {
      discardedTimerRef.current = null;
      noticeUpRef.current = false;
      setDiscardedState(null);
    }, DRAFT_UNDO_SECONDS * 1000);
  }
  function clearDiscardedDraft() {
    stopDiscardTimer();
    noticeUpRef.current = false;
    setDiscardedState(null);
  }
  /**
   * The notice is held (WCAG 2.2.1): the pointer is over Undo, the employee moved
   * focus onto it themselves, or a screen reader is on. The timer stops, and
   * restarts with its full time once the hold ends. The focus the notice moves to
   * Undo on its own is not a hold.
   */
  function holdDiscardNotice(held: boolean) {
    if (held) stopDiscardTimer();
    else if (noticeUpRef.current) startDiscardTimer();
  }
  useEffect(
    () => () => {
      if (discardedTimerRef.current !== null) clearTimeout(discardedTimerRef.current);
    },
    []
  );

  /** A read of conversation *id* landed (or was painted from the cache) with this draft. */
  const syncDraft = useCallback((id: string, saved: ConversationDraftOut | null | undefined) => {
    if (conversationIdRef.current !== id) return;
    setDraftState({ id, draft: saved ?? null });
  }, []);

  /**
   * Save the composer's text as the open conversation's draft and, on success,
   * clear the composer: the text is now the draft (the pill), and clicking the
   * pill puts it back. The clear is guarded: only for the
   * conversation the save belongs to, only while the composer still holds
   * exactly the saved text (typing during the save is kept), never after a send
   * (the epoch path) and never for a save a newer one has superseded. A failed
   * save keeps the text.
   */
  async function saveDraft() {
    const id = conversationIdRef.current;
    const client = clientRef.current;
    const text = inputTextRef.current;
    if (!id || !client || text.trim() === "") return;
    const epoch = draftEpochOf(id);
    const seq = ++draftSaveSeqRef.current;
    setDraftError(null);
    setDraftAnnouncement("");
    try {
      const saved = await client.saveConversationDraft(id, text);
      if (draftEpochOf(id) !== epoch) {
        // A message was sent while this save was in flight: the server may have
        // committed the save after the send removed the draft. Remove it again
        // (idempotent) so the sent text does not come back as a draft.
        // Only when no newer save has started since: that one's draft is the
        // employee's follow-up and must stay.
        if (draftSaveSeqRef.current === seq)
          void client.deleteConversationDraft(id).catch(() => {});
        return;
      }
      // Only the latest save counts: an older one answering late must not put
      // its older text on screen.
      if (draftSaveSeqRef.current !== seq) return;
      setCachedDraft(id, saved);
      if (conversationIdRef.current !== id) return;
      setDraftState({ id, draft: saved });
      setDraftAnnouncement(DRAFT_SAVED_ANNOUNCEMENT);
      setDraftFocus(null);
      clearDiscardedDraft();
      if (inputTextRef.current === text) setInputText("", id);
    } catch (err) {
      if (draftSaveSeqRef.current !== seq || conversationIdRef.current !== id) return;
      // A 422 carries its own sentence (a draft over the length limit).
      setDraftError(
        err instanceof ApiError && err.status === 422 && typeof err.detail === "string"
          ? err.detail
          : DRAFT_SAVE_FAILED
      );
    }
  }

  /** Put the draft's text in the composer, replacing what is there. The draft stays saved. */
  function loadDraft() {
    if (draft) setInputText(draft.text);
  }

  /** Delete the open conversation's draft (the pill's ×). */
  async function discardDraft() {
    const id = conversationIdRef.current;
    const client = clientRef.current;
    if (!id || !client) return;
    const epoch = draftEpochOf(id);
    const text = draftState?.id === id ? (draftState.draft?.text ?? "") : "";
    setDraftError(null);
    setDraftAnnouncement("");
    setDraftFocus(null);
    try {
      await client.deleteConversationDraft(id);
      if (draftEpochOf(id) !== epoch) return;
      setCachedDraft(id, null);
      if (conversationIdRef.current !== id) return;
      setDraftState({ id, draft: null });
      // Offer the undo: the discarded text was the only copy.
      if (text.trim() !== "") {
        clearDiscardedDraft();
        noticeUpRef.current = true;
        setDiscardedState({ id, text });
        setDraftAnnouncement(DRAFT_DISCARDED_ANNOUNCEMENT);
        startDiscardTimer();
      }
    } catch {
      if (conversationIdRef.current !== id) return;
      setDraftError(DRAFT_DISCARD_FAILED);
    }
  }

  /** Put the just-discarded draft back (the notice's Undo): a PUT of its text. */
  async function undoDiscardDraft() {
    const notice = discardedDraft;
    const client = clientRef.current;
    if (!notice || !client) return;
    const { id, text } = notice;
    const epoch = draftEpochOf(id);
    const seq = ++draftSaveSeqRef.current;
    clearDiscardedDraft();
    setDraftError(null);
    setDraftAnnouncement("");
    try {
      const saved = await client.saveConversationDraft(id, text);
      if (draftEpochOf(id) !== epoch) {
        // A message was sent meanwhile: remove what the late PUT committed.
        if (draftSaveSeqRef.current === seq)
          void client.deleteConversationDraft(id).catch(() => {});
        return;
      }
      if (draftSaveSeqRef.current !== seq) return;
      setCachedDraft(id, saved);
      if (conversationIdRef.current !== id) return;
      setDraftState({ id, draft: saved });
      setDraftAnnouncement(DRAFT_RESTORED_ANNOUNCEMENT);
      requestDraftFocus("pill");
    } catch {
      if (draftEpochOf(id) !== epoch) return;
      // The text must not be lost: hand it back to the composer (below what is
      // already typed there), whichever conversation is open now.
      if (conversationIdRef.current === id) {
        const current = inputTextRef.current;
        setInputText(current.trim() === "" ? text : `${current}\n\n${text}`, id);
        setDraftError(DRAFT_UNDO_FAILED);
        requestDraftFocus("composer");
      } else {
        const current = getComposerText(id);
        setComposerText(id, current.trim() === "" ? text : `${current}\n\n${text}`);
      }
    }
  }

  useEffect(() => {
    detailedViewRef.current = detailedView;
  }, [detailedView]);

  useEffect(() => {
    debugViewRef.current = debugView;
  }, [debugView]);

  /** This turn's debug request: the grant AND the switch. */
  function wantsDebug(): boolean {
    return canDebugRef.current && debugViewRef.current;
  }

  useEffect(() => {
    setSetting("debugView", debugView);
  }, [debugView]);

  useEffect(() => {
    if (!viewModeSetRef.current) return;
    if (viewMode === "default_on" || viewMode === "default_off") {
      setSetting("detailedView", detailedView);
    } else {
      clearSetting("detailedView");
    }
  }, [detailedView, viewMode]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: adapter and onSignOut are accessed via refs so the socket is created once for the component's lifetime; reconnect is handled internally via shouldReconnect/RECONNECT_DELAYS_MS
  useEffect(() => {
    let destroyed = false;
    const workspaceUrl = adapterRef.current.getWorkspaceUrl();

    const RECONNECT_DELAYS_MS = [1000, 2000, 4000, 8000, 16000];

    function shouldReconnect(code: number): boolean {
      // Reconnect on transport-level drops; not on application-level closes.
      return code === 1001 || code === 1006 || code === 1011;
    }

    function disconnectReasonFor(code: number): "recoverable" | "auth" | "version" | "other" {
      if (code === 4001) return "auth";
      if (code === 1003) return "version";
      if (shouldReconnect(code)) return "recoverable";
      return "other";
    }

    async function refetchOpenConversation() {
      const client = clientRef.current;
      const conversationId = conversationIdRef.current;
      if (!client || !conversationId) return;
      const sendsAtStart = sendCountRef.current;
      lastFrameAtRef.current = Date.now();
      try {
        const detail = await client.getConversation(conversationId);
        // Still the same conversation, still this engine — and nothing sent
        // meanwhile? A turn sent after the reconnect is live: its own frames
        // tell its story, and the stored state is already behind it, so the
        // re-read is simply skipped (not retried later).
        if (destroyed || conversationIdRef.current !== conversationId) return;
        if (sendCountRef.current !== sendsAtStart) return;
        currentTurnIdRef.current = null;
        setInputDisabled(false);
        setCachedDraft(conversationId, detail.draft);
        setDraftState({ id: conversationId, draft: detail.draft ?? null });
        applyHydratedTurns(detail.messages, detail.active_turn);
      } catch {
        // Best effort: the turns on screen stay as they are.
      }
    }

    refetchOpenConversationRef.current = refetchOpenConversation;

    function connect() {
      const client = clientRef.current;
      if (!client || destroyed) return;
      const connId = ++activeConnIdRef.current;
      setWsStatus("connecting");
      const conn = client.connectChat({
        onOpen: () => {
          if (!destroyed && activeConnIdRef.current === connId) {
            attemptsRef.current = 0;
            setWsStatus("open");
            setDisconnectReason(null);
            // On a RE-connect, re-read the open
            // conversation. A turn in flight when the socket dropped was
            // cancelled server-side and stored no reply; the refetch shows
            // its prompt as unanswered, with ↻ Retry (`buildHydratedTurns`).
            if (everOpenedRef.current) void refetchOpenConversation();
            everOpenedRef.current = true;
          }
          // Announce relay capability so the backend registers this
          // connection in the per-user registry.  Only Electron adapters
          // implement onLocalDispatch; web/mobile do not send the frame.
          if (adapterRef.current.onLocalDispatch) {
            connectionRef.current?.sendRaw({ type: "relay_announce" });
          }
        },
        onClose: (event) => {
          if (destroyed || activeConnIdRef.current !== connId) return;
          const code = event?.code ?? 1006;
          const reason = disconnectReasonFor(code);

          if (reason === "recoverable" && attemptsRef.current < RECONNECT_DELAYS_MS.length) {
            const delay = RECONNECT_DELAYS_MS[attemptsRef.current];
            attemptsRef.current++;
            setWsStatus("connecting");
            reconnectTimerRef.current = setTimeout(() => {
              if (!destroyed) connect();
            }, delay);
          } else {
            setDisconnectReason(reason);
            setWsStatus("closed");
          }
        },
        onError: () => {
          if (!destroyed && activeConnIdRef.current === connId) setWsStatus("error");
        },
        onFrame: (f) => onFrameRef.current?.(f),
      });
      connectionRef.current = conn;
    }

    connectRef.current = connect;

    onFrameRef.current = (rawFrame: unknown) => {
      lastFrameAtRef.current = Date.now();
      const frame = rawFrame as {
        type: string;
        event_type?: string;
        ts?: string | null;
        sequence?: number;
        actor?: string;
        payload?: Record<string, unknown>;
        content?: string;
        detail?: string;
        mcp_server_id?: string;
        mcp_server_name?: string;
        reason?: string;
        authorize_url?: string;
        state?: string;
        // needs_credential fields — mirrors ConsentStatus's shape.
        credential_scheme?: string;
        // Error / needs_consent / needs_credential: the stored
        // user message this turn ran — what a resend names in `retry_of`.
        user_message_id?: string | null;
        // Error / needs_consent / needs_credential: the writes
        // the prompt had already dispatched.
        wrote_tools?: string[];
        // Error: whether re-running the prompt can help.
        retryable?: boolean;
        // Error: the turn's tool calls were kept - Continue is
        // offered next to ↻ Retry. Absent means false.
        can_continue?: boolean;
        // Recovery frame: the model's own recovery.
        // (`event_type` above carries llm_retrying / llm_fallback.)
        // `model_name`: the backup's display name,
        // sent only when the turn's trace streams.
        model_name?: string | null;
        // Recovery `llm_retrying`: the wait before the retry,
        // its number and the model's `max_retries` — always sent.
        wait_ms?: number | null;
        attempt?: number | null;
        max_attempts?: number | null;
        // stream_reset frame: which model regenerates the
        // answer (`reason` above carries connection_dropped / model_error).
        model?: string;
        // tool_limit_prompt frame: the soft tool-call limit's
        // pause (`request_id` below is echoed on the reply).
        calls_made?: number;
        soft_limit?: number;
        hard_limit?: number | null;
        conversation_id?: string;
        turn_id?: string;
        title?: string;
        clarification?: boolean;
        // conversation_created fields
        personas?: ConversationPersonaChip[];
        // local_dispatch_request fields
        request_id?: string;
        server_id?: string;
        server_display_name?: string;
        tool?: string;
        // local_dispatch_request: an object; tool_confirm_prompt: [{name, value, truncated}]
        arguments?:
          | Record<string, unknown>
          | { name: string; value: string; truncated?: boolean }[];
        command?: string;
        args?: string[];
        env?: Record<string, string>;
        // Response frame: files the environment delivered
        files?: { id: string; filename: string; media_type: string; byte_size: number }[];
        // response / error / pause frames: the turn changed the caller's personal
        // skills
        skills_changed?: boolean;
        // Response frame: the next message the turn suggested
        suggested_prompt?: string | null;
        // Response frame: the save-as chip the turn offered
        save_as_suggestion?: SaveAsSuggestionOut | null;
        // Response frame: tokens and estimated cost, only when
        // the user's setting allows
        usage?: UsageOut | null;
        // Response frame: the questions the turn asked
        user_choices?: UserChoiceOut[];
        // Response frame: the reveal box's secrets, ids and labels only
        secrets?: SecretItemOut[];
        // user_choice_prompt frame: the `ask_user` question
        // (`request_id` below is echoed on the reply)
        question?: string;
        options?: { label: string; description?: string | null }[];
        multiple?: boolean;
        allow_other?: boolean;
        // ...a secret question: what is asked, never a value
        secret?: { label: string; tool: string; origin?: string | null };
        // tool_confirm_prompt frame: the tool that asks before it runs
        // (`request_id` is echoed on the reply)
        // (`tool` and `arguments` are declared above: local_dispatch_request's.)
        server?: string;
        more_arguments?: number;
        dont_ask_again_offered?: boolean;
        destructive?: boolean;
        // Response frame: the stored answer's id, the prompt's id and
        // the writes its turn dispatched (for ↻ Retry), and whether it ended
        // on the model's output limit.
        message_id?: string | null;
        cut_off?: boolean;
        cut_off_reason?: "length" | "context_window" | "stopped" | null;
        // Response frame: the run stubbed some earlier tool results
        tool_results_compacted?: boolean;
        // Response frame (a stopped answer) and error frame (`stopped`): the Stop restarted the
        // workspace's background processes.
        workspace_daemons_restarted?: boolean;
        // chain_step frame: the persona step this turn id starts (1 = the second persona)
        step?: number;
        // Summarised frame: this is the conversation's first summary
        first?: boolean;
        // Error frame: the code - `stopped` when the user pressed Stop.
        code?: string;
        // text_chunk frame: where the chunk starts in the
        // text streamed since the turn began or its last stream_reset.
        offset?: number;
        // turn_state frame: where the conversation's turn is.
        wait_reason?:
          | "capacity"
          | "user_limit"
          | "no_runner"
          | "tool_limit"
          | "desktop"
          | "user_choice"
          | "tool_confirm"
          | null;
        text?: string;
        // tool_image fields
        data?: string;
        media_type?: string;
        // Consult frame fields — mirrors `PersonaConsultedPayload`'s own keys.
        target_persona_id?: string;
        target_persona_name?: string;
        target_skill_id?: string | null;
        status?: string;
        tool_calls?: number;
        // Routed frame fields —
        // mirrors `RoutedPayload`'s own keys.
        persona_id?: string;
        persona_name?: string;
        persona_icon_url?: string | null;
        // User-channel `conversation_activity` frame
        activity?: ConversationActivity | null;
        // Progress frame: what the turn is doing; also the
        // `turn_state` frame's `progress` object (kind + names, no `type`).
        kind?: string;
        server_name?: string | null;
        progress?: {
          kind?: string | null;
          server_name?: string | null;
          persona_name?: string | null;
        } | null;
      };

      // Files sent with the last turn: the server refusing
      // the send (an `error` frame with no `turn_id`, before any turn existed)
      // leaves them pending, so they are deleted; any frame of a turn shows
      // the server took them.
      if (sentUploadIdsRef.current.length > 0) {
        if (frame.type === "error" && !frame.turn_id) {
          const refused = sentUploadIdsRef.current;
          sentUploadIdsRef.current = [];
          for (const id of refused) deleteUploadBestEffort(id);
        } else if (frame.turn_id === currentTurnIdRef.current || frame.type === "response") {
          sentUploadIdsRef.current = [];
        }
      }

      // local_dispatch_request — route to the adapter's onLocalDispatch hook.
      // If the adapter doesn't implement it (web/mobile) reply with unsupported.
      if (frame.type === "local_dispatch_request" && frame.request_id) {
        const requestId = frame.request_id;
        console.log(
          "[useChatEngine] local_dispatch_request received: server=%s tool=%s request_id=%s",
          frame.server_id,
          frame.tool,
          requestId
        );
        const dispatch = adapterRef.current.onLocalDispatch;
        void (async () => {
          let reply: { ok: boolean; result?: unknown; error?: { code: string; message: string } };
          try {
            if (!frame.server_id) {
              // Fail closed: an id-less frame (a backend that
              // predates ids) must never become a pool/consent key.
              reply = {
                ok: false,
                error: {
                  code: "protocol_mismatch",
                  message: "The local tool request carried no server id; update the app.",
                },
              };
            } else if (dispatch) {
              reply = await dispatch({
                server_id: frame.server_id,
                server_display_name: frame.server_display_name ?? "",
                tool: frame.tool ?? "",
                arguments: (Array.isArray(frame.arguments) ? {} : frame.arguments) ?? {},
                command: frame.command ?? "",
                args: frame.args ?? [],
                env: frame.env,
              });
            } else {
              reply = {
                ok: false,
                error: { code: "unsupported", message: "This client cannot run local tools" },
              };
            }
          } catch (err) {
            reply = {
              ok: false,
              error: {
                code: "exec_error",
                message: err instanceof Error ? err.message : String(err),
              },
            };
          }
          const conn = connectionRef.current;
          if (conn) {
            console.log(
              "[useChatEngine] sending local_dispatch_result request_id=%s ok=%s",
              requestId,
              reply.ok
            );
            try {
              conn.sendRaw({
                type: "local_dispatch_result",
                request_id: requestId,
                ok: reply.ok,
                ...(reply.result !== undefined ? { result: reply.result } : {}),
                ...(reply.error !== undefined ? { error: reply.error } : {}),
              });
            } catch (err) {
              console.error(
                "[useChatEngine] failed to send local_dispatch_result (request_id=%s):",
                requestId,
                err
              );
            }
          } else {
            console.error(
              "[useChatEngine] cannot send local_dispatch_result: no connection (request_id=%s)",
              requestId
            );
          }
        })();
        return;
      }

      // Frames may have been missed (the server's bus
      // reconnected, or a frame arrived out of sequence). Read again what is on
      // screen: the open conversation here (when the frame is about it, or about
      // all), the list and its dots through the caller.
      if (frame.type === "resync") {
        if (!frame.conversation_id || frame.conversation_id === conversationIdRef.current) {
          // Never over a turn this client started and is streaming (the same
          // guard as the focus re-read): its own closing frame, or its
          // reconnect, tells the rest.
          if (!turnsRef.current.some((t) => isTurnInFlight(t) && !t.attached)) {
            void refetchOpenConversationRef.current?.();
          }
        }
        optsRef.current?.onResync?.();
        return;
      }

      // The liveness beat of the process running a turn: nothing to show.
      if (frame.type === "turn_alive") return;

      // The user channel concerns the sidebar, never the
      // turn on screen - hand it over before any turn bookkeeping.
      if (isUserChannelFrame(frame)) {
        optsRef.current?.onUserChannelFrame?.(frame);
        return;
      }

      // A closing frame that names another conversation (a Stop of one that is
      // not open - the Dashboard sends those) is not this turn's. A new chat has no
      // conversation yet, so any named one is another's: its own frames come after
      // `conversation_created`.
      if (
        (frame.type === "error" || frame.type === "response") &&
        frame.conversation_id &&
        frame.conversation_id !== conversationIdRef.current
      ) {
        return;
      }

      // conversation_created is sent before any turn messages — handle it first.
      if (frame.type === "conversation_created" && frame.conversation_id) {
        conversationIdRef.current = frame.conversation_id;
        justCreatedConversationRef.current = frame.conversation_id;
        // The selection just made is now committed server-side — clear the pending picker state so it can't be re-sent (the
        // server would ignore it anyway) or shown stale on a later "New".
        setSelectedPersonaIds([]);
        // Server-authoritative copy of that same selection — see conversationPersonas' own declaration for why this is
        // needed at all rather than just re-reading ConversationDetail.
        setConversationPersonas(frame.personas ?? []);
        optsRef.current?.onConversationCreated?.(frame.conversation_id);
        return;
      }

      if (frame.type === "title_updated") {
        optsRef.current?.onTurnComplete?.();
        const isCurrentConv = frame.conversation_id === conversationIdRef.current;
        if (detailedViewRef.current && isCurrentConv && frame.title) {
          const lastTurn = turnsRef.current[turnsRef.current.length - 1];
          if (lastTurn) {
            setSystemNotes((prev) => [
              ...prev,
              {
                id: newId(),
                kind: "title_generated" as const,
                content: `Title generated: "${frame.title}"`,
                insertAfterTurnId: lastTurn.id,
              },
            ]);
          }
        }
        return;
      }

      // Trace events are hoisted before the turnId guard: they may arrive just after
      // the terminal error/response frame clears currentTurnIdRef, and lastTurnIdRef
      // lets them still attach to the right turn.
      if (frame.type === "trace_event") {
        // A frame naming its own turn (`turn_id`, the
        // id this client sent) goes to that turn — the first turn's title
        // row arrives after the turn ended, possibly while the next one
        // runs. Without it (an older server, or an id no turn here has),
        // the current or last turn, as before.
        const fallbackId = currentTurnIdRef.current ?? lastTurnIdRef.current;
        const ownId = frame.turn_id;
        if (!ownId && !fallbackId) return;

        // The row that ends a call's live view carries the call's id.
        const endedCall = (frame.payload as { call_id?: unknown } | undefined)?.call_id;
        if (
          typeof endedCall === "string" &&
          LIVE_VIEW_END_EVENTS.includes(frame.event_type ?? "")
        ) {
          setTurns((prev) =>
            prev.map((t) =>
              t.liveViews?.some((v) => v.callId === endedCall)
                ? { ...t, liveViews: markToolLiveEnding(t.liveViews, endedCall) }
                : t
            )
          );
        }

        const traceEvent: TraceEventFrame = {
          type: "trace_event",
          event_type: frame.event_type ?? "",
          sequence: frame.sequence ?? 0,
          actor: frame.actor ?? "",
          payload: frame.payload ?? {},
          // Absent from an older server.
          ...(frame.ts ? { ts: frame.ts } : {}),
        };

        setTurns((prev) => {
          const targetId =
            ownId && prev.some((t) => t.id === ownId) ? ownId : (fallbackId ?? undefined);
          if (!targetId) return prev;
          return prev.map((t) => {
            if (t.id !== targetId) return t;

            // `Turn.persona` is built ONLY from
            // the dedicated `routed` frame below, not from a `group_routed`
            // `trace_event` — that frame is gated by detailed-view mode and
            // would leave the pill dark on a default/locked_off deployment
            // (the same reasoning already established for
            // `Turn.consult`/`persona_consulted` below). This branch's ONLY
            // job for EVERY event type, `group_routed`/`persona_consulted`
            // included, is the generic push into `traceEvents` (for
            // `TracePanel`'s own, still detailed-view-gated, trace line) —
            // no marker/pill logic here, so there is nothing to
            // double-apply when both frames arrive for the same event under
            // detailed view.
            return { ...t, traceEvents: [...t.traceEvents, traceEvent] };
          });
        });
        return;
      }

      // A dedicated frame for `group_routed`,
      // sent unconditionally (`backend/api/chat.py`'s `_send_trace_frame`)
      // regardless of detailed-view mode — the persona pill is a
      // normal-view element, same reasoning as the `consult` frame below.
      // Hoisted before the turnId guard for the same reason `trace_event`
      // is above.
      // The model's automatic recovery — sent
      // unconditionally (`_send_trace_frame`'s `recovery` frame), whatever
      // the Detailed view setting, so the pending bubble can say so.
      if (frame.type === "recovery") {
        const targetId = currentTurnIdRef.current ?? lastTurnIdRef.current;
        if (!targetId) return;
        // A frame naming another turn is not this
        // turn's recovery — drop it, as `stream_reset` does.
        if (frame.turn_id && frame.turn_id !== targetId) return;
        const recovery =
          frame.event_type === "llm_fallback"
            ? "fallback"
            : frame.event_type === "llm_retrying"
              ? "retrying"
              : null;
        if (!recovery) return;
        const recoveryModel = recovery === "fallback" ? (frame.model_name ?? undefined) : undefined;
        // The retry's wait, for the bubble's countdown — its end
        // is fixed on the wall clock at receipt. A later frame replaces it;
        // a switch to a backup ends it (that model has its own retries).
        const retryWait: RetryWait | undefined =
          recovery === "retrying" && typeof frame.wait_ms === "number"
            ? {
                attempt: frame.attempt ?? 1,
                maxAttempts: frame.max_attempts ?? frame.attempt ?? 1,
                waitMs: frame.wait_ms,
                deadline: Date.now() + frame.wait_ms,
                ...(frame.model_name ? { modelName: frame.model_name } : {}),
              }
            : undefined;
        setTurns((prev) =>
          prev.map((t) =>
            t.id === targetId
              ? {
                  ...t,
                  recovery,
                  retryWait,
                  // A later hop names its own backup; a retry keeps the name.
                  ...(recovery === "fallback" ? { recoveryModel } : {}),
                }
              : t
          )
        );
        return;
      }

      // The next persona's step of a chained turn: its own bubble under the same prompt,
      // under the turn id the server gave the step (the line "Choosing the next persona…"
      // is the `routing_next` progress the step starts with).
      if (frame.type === "chain_step" && frame.turn_id) {
        const stepId = frame.turn_id;
        const step = typeof frame.step === "number" ? frame.step : 1;
        const previous = turnsRef.current.find((t) => t.id === lastTurnIdRef.current);
        currentTurnIdRef.current = stepId;
        lastTurnIdRef.current = stepId;
        setTurns((prev) =>
          prev.some((t) => t.id === stepId)
            ? prev
            : [
                ...prev,
                {
                  id: stepId,
                  // The prompt it answers (↻ Retry sends it); no user bubble is drawn for it.
                  userText: previous?.userText ?? "",
                  traceEvents: [],
                  responseText: "",
                  errorDetail: null,
                  status: "pending",
                  persona: null,
                  consentState: null,
                  credentialState: null,
                  userMessageId: frame.user_message_id ?? previous?.userMessageId ?? null,
                  chainStep: step,
                  progress: { kind: "routing_next" },
                  ...(previous?.attached ? { attached: true } : {}),
                },
              ]
        );
        return;
      }

      // The router found no further persona needed: the step it opened has no answer.
      if (frame.type === "chain_done") {
        const stepId = frame.turn_id;
        if (stepId && currentTurnIdRef.current === stepId) currentTurnIdRef.current = null;
        setTurns((prev) =>
          prev.filter(
            (t) =>
              !(
                t.id === stepId &&
                !t.responseText &&
                (t.chainStep !== undefined || t.isRetry === true)
              )
          )
        );
        optsRef.current?.onTurnComplete?.();
        return;
      }

      if (frame.type === "routed") {
        const targetId = currentTurnIdRef.current ?? lastTurnIdRef.current;
        if (!targetId) return;

        const rp = frame as unknown as RoutedFrame;
        const persona = personaFromRouted(rp);

        setTurns((prev) => prev.map((t) => (t.id === targetId ? { ...t, persona } : t)));
        return;
      }

      // Older messages were summarised for this turn. The line is
      // drawn once, at the turn that first summarised (`first`); every frame
      // moves `summaryVersion`, so a "Show summary" already open reads the
      // new text. Hoisted like `routed`: it may arrive after the turn's end.
      if (frame.type === "summarised") {
        setSummaryVersion((v) => v + 1);
        if (frame.first === true) {
          const fallbackId = currentTurnIdRef.current ?? lastTurnIdRef.current;
          const ownId = frame.turn_id;
          setTurns((prev) => {
            const targetId =
              ownId && prev.some((t) => t.id === ownId) ? ownId : (fallbackId ?? undefined);
            return targetId
              ? prev.map((t) => (t.id === targetId ? { ...t, summaryNote: true } : t))
              : prev;
          });
        }
        return;
      }

      // A dedicated frame for
      // `persona_consulted`, sent unconditionally (`backend/api/chat.py`'s
      // `_send_trace_frame`) regardless of detailed-view mode — the consult_persona
      // handoff divider is a normal-view element. Hoisted before the turnId
      // guard for the same reason `trace_event` is above.
      if (frame.type === "consult") {
        const targetId = currentTurnIdRef.current ?? lastTurnIdRef.current;
        if (!targetId) return;

        const cp = frame as unknown as ConsultFrame;

        setTurns((prev) =>
          prev.map((t) => {
            if (t.id !== targetId) return t;
            const nextConsult = applyConsultEvent(t.consult, cp, t.responseText.length);
            return nextConsult === t.consult ? t : { ...t, consult: nextConsult };
          })
        );
        return;
      }

      // Where the conversation's turn is - the answer to our
      // `watch`, and every queued / running / idle change after.
      if (frame.type === "turn_state") {
        if (frame.conversation_id && frame.conversation_id !== conversationIdRef.current) return;
        if (frame.status === "idle") {
          earlyChunksRef.current = [];
          pendingSnapshotRef.current = null;
          pendingProgressRef.current = null;
          // A turn this client only follows has ended: its closing frame may
          // have gone by before we watched - read what was stored.
          const undrawn = undrawnActiveForRef.current === conversationIdRef.current;
          undrawnActiveForRef.current = null;
          if (undrawn || turnsRef.current.some((t) => t.attached && t.status === "pending")) {
            void refetchOpenConversationRef.current?.();
          }
          return;
        }
        const waiting: Turn["waiting"] =
          frame.status !== "queued"
            ? undefined
            : frame.wait_reason === "capacity" ||
                frame.wait_reason === "user_limit" ||
                frame.wait_reason === "no_runner"
              ? frame.wait_reason
              : "starting";
        // The turn paused (it holds no task) - or went on
        // after its answer, which ends the pause and its question.
        const pausedFor: Turn["pausedFor"] =
          frame.status === "paused" &&
          (frame.wait_reason === "tool_limit" ||
            frame.wait_reason === "desktop" ||
            frame.wait_reason === "user_choice" ||
            frame.wait_reason === "tool_confirm")
            ? frame.wait_reason
            : undefined;
        // The text the turn has written so far (a reload mid-answer).
        const snapshotText =
          frame.status === "running" &&
          typeof frame.text === "string" &&
          !resetSeenRef.current.has(frame.turn_id ?? "")
            ? frame.text
            : "";
        // What the turn is doing now (the text, once begun, ends it).
        const snapshotProgress =
          frame.status === "running" && !snapshotText
            ? progressFromWire(frame.progress)
            : undefined;
        const current = currentTurnIdRef.current;
        if (!current) {
          // Running on the server, nothing running here (a reload, a second
          // tab): the stored state carries `active_turn`, which turns it live.
          if (snapshotText) {
            pendingSnapshotRef.current = { turnId: frame.turn_id ?? null, text: snapshotText };
          }
          if (snapshotProgress) {
            pendingProgressRef.current = {
              turnId: frame.turn_id ?? null,
              progress: snapshotProgress,
            };
          }
          void refetchOpenConversationRef.current?.();
          return;
        }
        const followed = turnsRef.current.find((t) => t.id === current);
        const nextId = followed?.attached && frame.turn_id ? frame.turn_id : current;
        if (nextId !== current) {
          currentTurnIdRef.current = nextId;
          lastTurnIdRef.current = nextId;
        }
        setTurns((prev) =>
          prev.map((t) => {
            if (t.id !== current) return t;
            const next = {
              ...t,
              id: nextId,
              waiting,
              pausedFor,
              // The question goes with the pause (a paused turn's own
              // `tool_limit_prompt` frame follows its `paused` state).
              toolLimitPrompt: pausedFor === "tool_limit" ? t.toolLimitPrompt : undefined,
              userChoicePrompt: pausedFor === "user_choice" ? t.userChoicePrompt : undefined,
              toolConfirmPrompt: pausedFor === "tool_confirm" ? t.toolConfirmPrompt : undefined,
              // A state without progress never wipes one a frame set.
              ...(snapshotProgress ? { progress: snapshotProgress } : {}),
            };
            // A turn this client follows shows the text written so far at once
            // and goes on from there.
            return snapshotText ? takeSnapshot(next, snapshotText) : next;
          })
        );
        return;
      }

      if (frame.type === "stream_reset") {
        // The text so far is discarded - also what was kept for a turn that is
        // not built yet, and any snapshot taken before this reset.
        resetSeenRef.current.add(frame.turn_id ?? "");
        earlyChunksRef.current = [];
        pendingSnapshotRef.current = null;
        pendingProgressRef.current = null;
      }
      const turnId = currentTurnIdRef.current;
      // What the turn is doing now, sent whatever the Detailed view
      // setting. Nothing follows the turn yet (a reload): kept for the turn the
      // read builds, like the early chunks.
      if (frame.type === "progress") {
        const progress = progressFromWire(frame);
        if (!progress) return;
        if (!turnId) {
          pendingProgressRef.current = { turnId: frame.turn_id ?? null, progress };
          return;
        }
        if (frame.turn_id && frame.turn_id !== turnId) return;
        // A tool returned (`reading_results`, always sent, whatever the Detailed view setting;
        // tools run one at a time): no call of this turn is running, so no live view is.
        const toolsDone = progress.kind === "reading_results";
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId
              ? {
                  ...t,
                  progress,
                  ...(toolsDone && t.liveViews
                    ? { liveViews: markToolLiveEnding(t.liveViews) }
                    : {}),
                }
              : t
          )
        );
        return;
      }
      if (
        !turnId &&
        frame.type === "text_chunk" &&
        frame.content &&
        typeof frame.offset === "number"
      ) {
        // Nothing here follows the turn yet (a reload: the conversation is being
        // read): keep the chunk for the turn that read builds.
        if (earlyChunksRef.current.length < MAX_EARLY_CHUNKS) {
          earlyChunksRef.current.push({
            turnId: frame.turn_id ?? null,
            offset: frame.offset,
            content: frame.content,
          });
        }
        return;
      }
      if (!turnId) return;

      if (
        frame.user_message_id &&
        (frame.type === "error" ||
          frame.type === "needs_consent" ||
          frame.type === "needs_credential")
      ) {
        lastUserMessageIdRef.current = frame.user_message_id;
      }
      if (frame.type === "needs_consent" || frame.type === "needs_credential") {
        pauseWroteToolsRef.current = frame.wrote_tools ?? [];
        // Kept on the turn too, for its ↻ Retry once it is left at
        // "Connected to X. Ask again to continue.".
        const userMessageId = frame.user_message_id ?? null;
        const wroteTools = frame.wrote_tools ?? [];
        setTurns((prev) =>
          prev.map((t) => (t.id === turnId ? { ...t, userMessageId, wroteTools } : t))
        );
      }

      // The answer streamed so far dropped mid-stream and is
      // being written again (once). Discard the turn's streamed text — the
      // regenerated answer streams in after this frame — and note which
      // model regenerates it, for the bubble's "regenerating" line.
      if (frame.type === "stream_reset") {
        if (frame.turn_id && frame.turn_id !== turnId) return;
        const regenerating = frame.model === "backup" ? "backup" : "same";
        const regenerationReason =
          frame.reason === "model_error" ? "model_error" : "connection_dropped";
        // A resumed attempt starts its text over under the same
        // turn id - nothing was regenerated, so no "regenerating" note.
        const resumed = frame.reason === "resumed";
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId
              ? {
                  ...t,
                  // A Continue starts over from the text it continued.
                  responseText: t.continuing?.base ?? "",
                  streamedChars: 0,
                  heldChunks: undefined,
                  // The line starts over with the rewritten answer.
                  progress: undefined,
                  ...(resumed ? {} : { regenerating, regenerationReason }),
                  // A consult divider's split point indexes the discarded text.
                  ...(t.consult && t.consult.splitAt > 0
                    ? { consult: { ...t.consult, splitAt: 0 } }
                    : {}),
                }
              : t
          )
        );
        return;
      }

      // The turn paused at its soft tool-call limit - the bubble
      // asks the employee whether to go on (`answerToolLimitPrompt`). Since
      // the turn holds no task while it waits and the
      // question has no time limit: it stays until it is answered (from this
      // or another device), the turn is stopped, or the turn goes on.
      if (frame.type === "tool_limit_prompt" && frame.request_id) {
        if (frame.turn_id && frame.turn_id !== turnId) return;
        const toolLimitPrompt = {
          requestId: frame.request_id,
          callsMade: frame.calls_made ?? 0,
          softLimit: frame.soft_limit ?? frame.calls_made ?? 0,
          hardLimit: frame.hard_limit ?? null,
        };
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId ? { ...t, toolLimitPrompt, pausedFor: "tool_limit" } : t
          )
        );
        return;
      }

      // The assistant asked the employee to choose (`ask_user`) - the
      // turn is paused and the bubble shows the card (`answerUserChoice`). Like
      // the soft limit's question it is stored with the turn and stays until it
      // is answered (from this or another device), the turn is stopped, or it
      // expires after 24 hours.
      if (frame.type === "user_choice_prompt" && frame.request_id && frame.question) {
        if (frame.turn_id && frame.turn_id !== turnId) return;
        const userChoicePrompt: UserChoicePrompt = {
          requestId: frame.request_id,
          question: frame.question,
          options: (frame.options ?? []).map((o) => ({
            label: o.label,
            description: o.description ?? null,
          })),
          multiple: frame.multiple === true,
          allowOther: frame.allow_other !== false,
          ...(frame.secret
            ? {
                secret: {
                  label: frame.secret.label,
                  tool: frame.secret.tool,
                  origin: frame.secret.origin ?? null,
                },
              }
            : {}),
        };
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId
              ? {
                  ...t,
                  userChoicePrompt,
                  pausedFor: "user_choice",
                  // The question is open again: our optimistic answer lost.
                  userChoices: dropPendingChoice(t.userChoices, frame.request_id),
                }
              : t
          )
        );
        return;
      }

      // A tool that asks before running is about to be called - the
      // turn is paused and the bubble shows the card (`respondToolConfirm`). Stored
      // with the turn like the other questions: it stays until it is answered (from
      // this or another device), the turn is stopped, or it expires after 24 hours.
      if (frame.type === "tool_confirm_prompt" && frame.request_id && frame.tool) {
        if (frame.turn_id && frame.turn_id !== turnId) return;
        const toolConfirmPrompt: ToolConfirmPrompt = {
          requestId: frame.request_id,
          tool: frame.tool,
          server: frame.server ?? "",
          arguments: (Array.isArray(frame.arguments) ? frame.arguments : []).map((a) => ({
            name: a.name,
            value: a.value,
            truncated: a.truncated === true,
          })),
          moreArguments: frame.more_arguments ?? 0,
          dontAskAgainOffered: frame.dont_ask_again_offered === true,
          destructive: frame.destructive === true,
        };
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId ? { ...t, toolConfirmPrompt, pausedFor: "tool_confirm" } : t
          )
        );
        return;
      }

      // A sandbox start the turn is waiting on. Live state
      // only — `ready` removes the line, `failed` keeps it as an
      // informational note until the turn ends. A frame naming another turn
      // is not this turn's start.
      if (frame.type === "environment_status") {
        const status = frame as unknown as EnvironmentStatusFrame;
        if (!status.environment) return;
        if (status.turn_id && status.turn_id !== turnId) return;
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId
              ? { ...t, environmentStarts: applyEnvironmentStatus(t.environmentStarts, status) }
              : t
          )
        );
        return;
      }

      // A tool call that may show a live view. Live state only,
      // like the environment start line: dropped when its call or the turn ends.
      if (frame.type === "tool_live") {
        const live = frame as unknown as ToolLiveFrame;
        if (live.turn_id && live.turn_id !== turnId) return;
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId ? { ...t, liveViews: applyToolLive(t.liveViews, live) } : t
          )
        );
        return;
      }

      if (frame.type === "text_chunk") {
        if (frame.turn_id && frame.turn_id !== turnId) return;
        const chunk = frame.content ?? "";
        const offset = typeof frame.offset === "number" ? frame.offset : null;
        if (chunk) {
          setTurns((prev) =>
            prev.map((t) => {
              if (t.id !== turnId) return t;
              // A chunk is part of the text only if it continues what this client
              // has; a turn it only follows (a reload, a
              // second device) holds chunks that start further on until the
              // snapshot of the text so far covers the gap, and
              // never shows a fragment.
              const taken = takeChunk(t, offset, chunk);
              if (taken === t) return t;
              return {
                ...taken,
                // The answer is being written - the progress line
                // gives way to the text.
                progress: undefined,
                // Text means the retry happened: the countdown stops, but
                // the wait is kept, so the line (and what a screen reader
                // was told) holds still.
                retryWait:
                  t.retryWait && !t.retryWait.ended ? { ...t.retryWait, ended: true } : t.retryWait,
              };
            })
          );
        }
        return;
      }

      if (frame.type === "tool_image" && frame.data) {
        const img = { data: frame.data, media_type: frame.media_type ?? "image/png" };
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId ? { ...t, toolImages: [...(t.toolImages ?? []), img] } : t
          )
        );
        return;
      }

      if (frame.type === "response") {
        currentTurnIdRef.current = null;
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId
              ? {
                  ...t,
                  toolLimitPrompt: undefined,
                  userChoicePrompt: undefined,
                  toolConfirmPrompt: undefined,
                  pausedFor: undefined,
                  environmentStarts: undefined,
                  liveViews: undefined,
                  retryWait: undefined,
                  progress: undefined,
                  waiting: undefined,
                  attached: undefined,
                  responseText: frame.content ?? "",
                  status: "done",
                  isClarification: frame.clarification === true,
                  files: frame.files && frame.files.length > 0 ? frame.files : undefined,
                  suggestedPrompt: frame.suggested_prompt || undefined,
                  saveAsSuggestion: toSaveAs(frame.save_as_suggestion),
                  // The stored questions replace the ones this client
                  // built from its own answers.
                  userChoices:
                    frame.user_choices && frame.user_choices.length > 0
                      ? frame.user_choices.map(toUserChoiceCard)
                      : t.userChoices,
                  // The reveal box (ids and labels; a value is fetched on Reveal).
                  // A Continue's frame says nothing of it: the answer keeps its box.
                  secrets: toTurnSecrets(frame.secrets) ?? (t.continuing ? t.secrets : undefined),
                  secretsUnavailable: t.continuing ? t.secretsUnavailable : undefined,
                  // Kept as the text it reached; Continue and ↻
                  // Retry (the prompt's id and writes come with the frame) act
                  // on it. A Continue's frame carries the WHOLE combined text.
                  cutOff: frame.cut_off === true ? true : undefined,
                  cutOffReason:
                    frame.cut_off === true ? (frame.cut_off_reason ?? "length") : undefined,
                  // A Continue's frame says nothing of it - the
                  // answer keeps what it had.
                  toolResultsCompacted:
                    frame.tool_results_compacted === true
                      ? true
                      : t.continuing
                        ? t.toolResultsCompacted
                        : undefined,
                  workspaceDaemonsRestarted:
                    frame.workspace_daemons_restarted === true ? true : undefined,
                  // A Continue's frame carries the answer's usage
                  // so far plus the Continue's own (merged by the server); a
                  // frame with none (the user may see none) keeps the turn's.
                  usage: frame.usage ?? t.usage,
                  // The text changed (a Continue lengthened it, the server dropped the
                  // verdict that reviewed the shorter one): the bubble reads its state again.
                  answerCheck: undefined,
                  messageId: frame.message_id ?? t.messageId ?? null,
                  userMessageId: frame.user_message_id ?? t.userMessageId ?? null,
                  retryable:
                    frame.cut_off === true ? (t.continuing ? t.retryable : true) : undefined,
                  wroteTools:
                    frame.cut_off === true && !t.continuing
                      ? (frame.wrote_tools ?? [])
                      : t.wroteTools,
                  continuing: undefined,
                  continueError: undefined,
                }
              : t
          )
        );
        if (frame.skills_changed === true) optsRef.current?.onSkillsChanged?.();
        optsRef.current?.onTurnComplete?.();
      } else if (frame.type === "error") {
        currentTurnIdRef.current = null;
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId && t.continuing
              ? {
                  // A failed Continue changes nothing on the server —
                  // the cut-off answer stays as it was, with its note, Continue
                  // and ↻ Retry, and the failure shown under it.
                  ...t,
                  toolLimitPrompt: undefined,
                  userChoicePrompt: undefined,
                  toolConfirmPrompt: undefined,
                  pausedFor: undefined,
                  environmentStarts: undefined,
                  liveViews: undefined,
                  retryWait: undefined,
                  progress: undefined,
                  responseText: t.continuing.base,
                  status: "done",
                  continuing: undefined,
                  // A Stop with nothing written yet is not a failure.
                  continueError:
                    frame.code === "stopped" ? undefined : (frame.detail ?? "An error occurred."),
                }
              : t.id === turnId
                ? {
                    ...t,
                    toolLimitPrompt: undefined,
                    userChoicePrompt: undefined,
                    toolConfirmPrompt: undefined,
                    pausedFor: undefined,
                    environmentStarts: undefined,
                    liveViews: undefined,
                    retryWait: undefined,
                    progress: undefined,
                    errorDetail: frame.detail ?? "An error occurred.",
                    status: "error",
                    // Secrets minted before the turn failed or was stopped are
                    // in the box under the error reply (ids and labels only).
                    secrets: toTurnSecrets(frame.secrets),
                    messageId: frame.secrets?.length
                      ? (frame.message_id ?? t.messageId)
                      : t.messageId,
                    // The user's Stop, between or during tool calls.
                    stopped: frame.code === "stopped" ? true : undefined,
                    workspaceDaemonsRestarted:
                      frame.code === "stopped" && frame.workspace_daemons_restarted === true
                        ? true
                        : undefined,
                    waiting: undefined,
                    attached: undefined,
                    // What ↻ Retry needs. A frame without
                    // `retryable` (e.g. the router's bare crash frame) is
                    // treated as not retryable.
                    userMessageId: frame.user_message_id ?? t.userMessageId ?? null,
                    retryable: frame.retryable === true,
                    // Continue from the kept tool calls.
                    canResume: frame.can_continue === true,
                    wroteTools: frame.wrote_tools ?? [],
                  }
                : t
          )
        );
        if (frame.skills_changed === true) optsRef.current?.onSkillsChanged?.();
        optsRef.current?.onTurnComplete?.();
      } else if (frame.type === "needs_consent") {
        const consent: ConsentStatus = {
          type: "needs_consent",
          mcp_server_id: frame.mcp_server_id ?? "",
          mcp_server_name: frame.mcp_server_name ?? "",
          reason: (frame.reason as ConsentStatus["reason"]) ?? "initial",
          authorize_url: frame.authorize_url ?? "",
        };
        if (frame.skills_changed === true) optsRef.current?.onSkillsChanged?.();
        void handleNeedsConsent(turnId, consent);
      } else if (frame.type === "needs_credential") {
        const credential: CredentialStatus = {
          type: "needs_credential",
          mcp_server_id: frame.mcp_server_id ?? "",
          mcp_server_name: frame.mcp_server_name ?? "",
          credential_scheme:
            (frame.credential_scheme as CredentialStatus["credential_scheme"]) ?? "bearer",
        };
        if (frame.skills_changed === true) optsRef.current?.onSkillsChanged?.();
        handleNeedsCredential(turnId, credential);
      }
    };

    async function init() {
      const [version, token] = await Promise.all([
        adapterRef.current.getAppVersion?.() ?? Promise.resolve(null),
        adapterRef.current.getAuthToken(),
      ]);

      const client = createClient({
        baseUrl: workspaceUrl,
        getToken: () => token,
        ...(adapterRef.current.getCsrfToken && {
          getCsrfToken: () => adapterRef.current.getCsrfToken?.() ?? null,
        }),
        ...(version != null && { appVersion: version }),
        ...(adapterRef.current.getTransport && { transport: adapterRef.current.getTransport() }),
        onUnauthorized: () => {
          void onSignOutRef.current();
        },
      });
      clientRef.current = client;
      if (!destroyed) setReadyClient(client);

      const [tenantConfig, meResult] = await Promise.allSettled([
        client.getTenantConfig(),
        token ? client.getMe() : client.getWebMe(),
      ]);

      if (destroyed) return;

      if (tenantConfig.status === "rejected") {
        const err = tenantConfig.reason;
        if (err instanceof ApiError && err.status === 426) {
          adapterRef.current.forceUpdate?.();
          return;
        }
      }

      if (tenantConfig.status === "fulfilled") {
        const cfg = tenantConfig.value;
        setViewMode(cfg.detailed_view_mode);
        setDetailedView(resolveDetailedView(cfg.detailed_view_mode));
        viewModeSetRef.current = true;
        if (cfg.app_display_name) setAppDisplayName(cfg.app_display_name);
        if (cfg.welcome_message) setWelcomeMessage(cfg.welcome_message);
        if (cfg.support_email) adapterRef.current.setSupportEmail?.(cfg.support_email);
      }

      if (meResult.status === "fulfilled") {
        canDebugRef.current = meResult.value.can_debug === true;
        setMe(meResult.value);
      }

      if (destroyed) return;

      connect();
    }

    init().catch(() => {
      if (!destroyed) setWsStatus("error");
    });

    return () => {
      destroyed = true;
      refetchOpenConversationRef.current = null;
      if (reconnectTimerRef.current !== null) {
        clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
      connectionRef.current?.close();
      connectionRef.current = null;
      clientRef.current = null;
      setReadyClient(null);
    };
  }, []);

  // A turn belongs to the server, not to this socket. Watching the
  // open conversation (on every open of the socket and every change of the
  // conversation) subscribes this socket to its live frames: a turn that is
  // queued or running - started here, by another tab, or before a reload - is
  // answered with a `turn_state` frame and then followed to its end. A
  // conversation that does not exist yet (a new chat) has nothing to watch:
  // its first prompt subscribes the socket itself.
  useEffect(() => {
    if (wsStatus !== "open" || !openConversationId) return;
    const conn = connectionRef.current;
    const id = openConversationId;
    // What was kept for another conversation's followed turn is not this one's.
    earlyChunksRef.current = [];
    pendingSnapshotRef.current = null;
    pendingProgressRef.current = null;
    resetSeenRef.current = new Set();
    try {
      conn?.sendRaw({ type: "watch", conversation_id: id });
    } catch {
      // A socket that closed under us: the reconnect watches again.
    }
    return () => {
      try {
        conn?.sendRaw({ type: "unwatch", conversation_id: id });
      } catch {
        // Already closed: the server dropped the subscription with the socket.
      }
    };
  }, [wsStatus, openConversationId]);

  // A turn is followed live over the server's bus, wherever
  // it runs, so a turn on another device or tab needs no polling. What a socket
  // can still miss is what happened while the app was away - a phone returning
  // from the background has had its socket suspended - so when the app regains
  // focus the open conversation is read again, unless a turn this client started
  // is streaming (a re-read must never land over it).
  useEffect(
    () =>
      subscribeAppFocus(adapterRef.current, () => {
        if (turnsRef.current.some((t) => isTurnInFlight(t) && !t.attached)) return;
        void refetchOpenConversationRef.current?.();
      }),
    []
  );

  // The process running a turn this client follows
  // (a second device, a reload, a tab on another backend copy) beats with a
  // `turn_alive` frame; once nothing has arrived for TURN_SILENCE_REREAD_MS that
  // process is gone, and the conversation is read again - which ends the dead
  // attempt on the server and shows Continue / Retry, as the old poll once did.
  useEffect(() => {
    const timer = setInterval(() => {
      const followed = turnsRef.current.some(
        (t) => t.attached && t.status === "pending" && !t.pausedFor
      );
      if (!followed || Date.now() - lastFrameAtRef.current < TURN_SILENCE_REREAD_MS) return;
      lastFrameAtRef.current = Date.now();
      void refetchOpenConversationRef.current?.();
    }, TURN_SILENCE_CHECK_MS);
    return () => clearInterval(timer);
  }, []);

  async function handleNeedsConsent(turnId: string, consent: ConsentStatus) {
    if (popupOpenRef.current) return;

    const declined = await adapter.getDeclinedConsents();
    if (declined[consent.mcp_server_id]) {
      currentTurnIdRef.current = null;
      setTurns((prev) =>
        prev.map((t) =>
          t.id === turnId ? { ...t, status: "consent_declined", consentState: consent } : t
        )
      );
      return;
    }

    popupCountRef.current += 1;
    popupOpenRef.current = true;
    setInputDisabled(true);

    setTurns((prev) =>
      prev.map((t) =>
        t.id === turnId
          ? { ...t, status: "needs_consent", consentState: consent, progress: undefined }
          : t
      )
    );

    const popupStart = Date.now();
    let outcome: OAuthConsentOutcome = { status: "not_completed" };
    let popupBlockedMsg: string | null = null;
    try {
      const result = await adapter.openOAuthPopup(consent.authorize_url);
      // The window only hands back a one-time claim handle — the
      // connection is stored once this user claims it (one shared helper for
      // every platform).
      const client = clientRef.current;
      outcome = await finishOAuthConsent(
        (handle) =>
          client ? client.claimOAuthConsent(handle) : Promise.reject(new Error("Not connected")),
        result
      );
    } catch (err) {
      popupBlockedMsg = err instanceof Error ? err.message : "Could not open consent window.";
    } finally {
      popupOpenRef.current = false;
    }

    if (popupBlockedMsg !== null) {
      const msg = popupBlockedMsg;
      currentTurnIdRef.current = null;
      setTurns((prev) =>
        prev.map((t) => (t.id === turnId ? { ...t, status: "error", errorDetail: msg } : t))
      );
      setInputDisabled(false);
      return;
    }

    if (outcome.status === "claim_failed") {
      // The consent completed but was not stored: not a decline — keep the
      // inline Connect button so asking again starts a fresh consent.
      const msg = outcome.message;
      currentTurnIdRef.current = null;
      setTurns((prev) =>
        prev.map((t) =>
          t.id === turnId
            ? {
                ...t,
                status: "consent_declined",
                consentState: consent,
                errorDetail: `Couldn't finish connecting to ${consent.mcp_server_name}. ${msg}`,
              }
            : t
        )
      );
      setInputDisabled(false);
      return;
    }

    if (outcome.status === "connected") {
      await adapter.clearDeclinedConsent(consent.mcp_server_id);
      const elapsed = Date.now() - popupStart;

      // No automatic resend when the paused prompt already wrote.
      if (
        elapsed < 60_000 &&
        lastOriginalMessageRef.current &&
        pauseWroteToolsRef.current.length === 0
      ) {
        const originalText = lastOriginalMessageRef.current;
        currentTurnIdRef.current = null;
        setTurns((prev) => prev.filter((t) => t.id !== turnId));
        setInputDisabled(false);
        retrySend(originalText);
      } else {
        currentTurnIdRef.current = null;
        setTurns((prev) =>
          prev.map((t) =>
            t.id === turnId
              ? {
                  ...t,
                  status: "consent_declined",
                  consentState: { ...consent, type: "consent_declined" },
                  errorDetail: `Connected to ${consent.mcp_server_name}. Ask again to continue.`,
                }
              : t
          )
        );
        setInputDisabled(false);
      }
    } else {
      await adapter.setDeclinedConsent(consent.mcp_server_id, consent.mcp_server_name);
      clientRef.current?.reportOauthDeclined(consent.mcp_server_id).catch(() => {});
      const label =
        consent.reason === "initial"
          ? "Connection"
          : consent.reason === "renewal"
            ? "Reconnection"
            : "Authorization";
      currentTurnIdRef.current = null;
      setTurns((prev) =>
        prev.map((t) =>
          t.id === turnId
            ? {
                ...t,
                status: "consent_declined",
                consentState: consent,
                errorDetail: `${label} cancelled. Ask again to retry.`,
              }
            : t
        )
      );
      setInputDisabled(false);
    }
  }

  /**
   * Re-sends the last prompt as a new turn — after consent or a credential.
   * Names the stored message in `retry_of` when the server sent its id
   *so the server reuses its text and stored attachments and
   * stores nothing new; `text` is still sent and shown in the new turn.
   */
  function retrySend(text: string) {
    const conn = connectionRef.current;
    if (!conn || !text) return;

    const turnId = newId();
    currentTurnIdRef.current = turnId;
    lastTurnIdRef.current = turnId;

    setTurns((prev) => [
      ...prev,
      {
        id: turnId,
        userText: text,
        traceEvents: [],
        responseText: "",
        errorDetail: null,
        status: "pending",
        persona: null,
        consentState: null,
        credentialState: null,
        skillId: lastInvokedSkillIdRef.current,
      },
    ]);
    noteSend();
    conn.send(
      text,
      detailedViewRef.current,
      conversationIdRef.current ?? undefined,
      selectedPersonaIds.length > 0 ? selectedPersonaIds : undefined,
      lastInvokedSkillIdRef.current ?? undefined,
      turnId,
      { debug: wantsDebug(), retryOf: lastUserMessageIdRef.current ?? undefined }
    );
  }

  /**
   * Send the composer's text (and its attachments). With *override* (the
   * save-as chip's request) it sends that text instead, as if typed, but touches nothing
   * of the composer: a half-typed message, its attachments and the invoked skill stay.
   */
  function handleSend(override?: string) {
    const quick = typeof override === "string";
    const text = (quick ? override : inputText).trim();
    const sendAttachments = quick ? [] : attachments;
    const sendSkill = quick ? null : invokedSkill;
    const hasAttachments = sendAttachments.length > 0;
    // Allow send if there is text, OR attachments (image-only send); block if both empty.
    // A file still uploading, or one that failed, holds the send back: the
    // frame names uploaded ids only.
    if (
      (!text && !hasAttachments) ||
      sendAttachments.some((a) => a.state !== "ready") ||
      !connectionRef.current ||
      wsStatus !== "open" ||
      sendingBlocked(turns) ||
      inputDisabled
    )
      return;

    // A sandbox-only file the composer no longer accepts (the environment
    // persona was deselected) fails here instead of being refused by the
    // server. Checked before the last-turn state below is reset: a send that
    // does not happen must leave it alone.
    if (sendAttachments.some((a) => a.sandboxOnly && !filePolicyRef.current.accepts)) {
      revalidateAttachments(filePolicyRef.current);
      return;
    }

    popupCountRef.current = 0;
    lastOriginalMessageRef.current = text;
    lastInvokedSkillIdRef.current = sendSkill?.id ?? null;
    lastUserMessageIdRef.current = null;
    pauseWroteToolsRef.current = [];

    const attachmentIds = sendAttachments.flatMap((a) => (a.attachmentId ? [a.attachmentId] : []));
    sentUploadIdsRef.current = attachmentIds;

    const turnId = newId();
    currentTurnIdRef.current = turnId;
    lastTurnIdRef.current = turnId;
    setTurns((prev) => [
      // A paused turn is stopped by this message: the
      // server ends it first, then runs the message. Shown as a stopped turn.
      ...prev.map((t) =>
        t.status === "pending" && t.pausedFor
          ? {
              ...t,
              status: "error" as const,
              errorDetail: STOPPED_TURN_DETAIL,
              stopped: true,
              pausedFor: undefined,
              toolLimitPrompt: undefined,
              userChoicePrompt: undefined,
              toolConfirmPrompt: undefined,
              attached: undefined,
            }
          : t
      ),
      {
        id: turnId,
        userText: text,
        traceEvents: [],
        responseText: "",
        errorDetail: null,
        status: "pending",
        persona: null,
        consentState: null,
        credentialState: null,
        skillId: sendSkill?.id ?? null,
        userAttachments: sendAttachments.some((a) => !a.sandboxOnly)
          ? sendAttachments
              .filter((a) => !a.sandboxOnly)
              .map((a) => ({
                id: a.attachmentId,
                blob: a.blob,
                media_type: a.media_type,
                filename: a.name,
              }))
          : undefined,
        userFiles: sendAttachments.some((a) => a.sandboxOnly)
          ? sendAttachments
              .filter((a) => a.sandboxOnly && a.attachmentId)
              .map((a) => ({
                id: a.attachmentId as string,
                filename: a.name,
                media_type: a.media_type,
                byte_size: a.size,
              }))
          : undefined,
      },
    ]);
    if (!quick) {
      setInputText("");
      setAttachments([]);
      // The server removed this conversation's saved draft with the prompt (any
      // device's send does); drop it here and from the cached read straight away.
      const sentId = conversationIdRef.current;
      if (sentId) draftEpochsRef.current.set(sentId, draftEpochOf(sentId) + 1);
      clearDiscardedDraft();
      if (conversationIdRef.current) {
        setCachedDraft(conversationIdRef.current, null);
        setDraftState({ id: conversationIdRef.current, draft: null });
      }
      setDraftAnnouncement("");
      // One turn only: the chip clears with the send.
      setInvokedSkill(null);
    }
    noteSend();
    connectionRef.current.send(
      text,
      detailedView,
      conversationIdRef.current ?? undefined,
      selectedPersonaIds.length > 0 ? selectedPersonaIds : undefined,
      sendSkill?.id,
      // Echoed as `turn_id` on this turn's frames, so the
      // text_chunk guard below matches and the answer renders as it streams.
      turnId,
      {
        debug: wantsDebug(),
        attachmentIds: attachmentIds.length > 0 ? attachmentIds : undefined,
        // The chip's send leaves the saved draft alone, on the server too.
        keepDraft: quick ? true : undefined,
      }
    );
  }

  /**
   * ↻ Retry: re-runs the stored prompt of *turnId* —
   * a failed turn, or one left at "Connected to X. Ask again to continue."
   * — as a new attempt under the same prompt (`isRetry`: no second user
   * bubble; the failed turn stays above as the record). Sends `retry_of`
   * with the turn's `userMessageId`, its invoked skill, and this turn's
   * debug request; the server reuses the stored text and attachments. The
   * caller offers it on the latest turn only, when nothing is pending, and
   * confirms first when the turn already wrote (`wroteTools`).
   */
  function retryTurn(turnId: string) {
    const conn = connectionRef.current;
    const turn = turns.find((t) => t.id === turnId);
    if (!conn || !turn?.userMessageId || pending || wsStatus !== "open") return;

    popupCountRef.current = 0;
    lastOriginalMessageRef.current = turn.userText;
    lastInvokedSkillIdRef.current = turn.skillId ?? null;
    lastUserMessageIdRef.current = turn.userMessageId;
    pauseWroteToolsRef.current = [];

    const newTurnId = newId();
    currentTurnIdRef.current = newTurnId;
    lastTurnIdRef.current = newTurnId;
    setTurns((prev) => [
      ...prev,
      {
        id: newTurnId,
        userText: turn.userText,
        traceEvents: [],
        responseText: "",
        errorDetail: null,
        status: "pending",
        persona: null,
        consentState: null,
        credentialState: null,
        skillId: turn.skillId ?? null,
        userMessageId: turn.userMessageId,
        isRetry: true,
      },
    ]);
    noteSend();
    conn.send(
      turn.userText,
      detailedViewRef.current,
      conversationIdRef.current ?? undefined,
      undefined,
      turn.skillId ?? undefined,
      newTurnId,
      { debug: wantsDebug(), retryOf: turn.userMessageId }
    );
  }

  /**
   * Continue a failed turn: carry on from the tool calls its
   * attempt already made instead of running them again. Like ↻ Retry the
   * prompt is the stored one (`isRetry`: a new attempt under it, no second
   * user bubble, the failed turn stays above as the record), but the frame
   * names it in `resume_of`; the server replays the kept calls to the
   * persona's model and streams its carry-on into the new turn. The caller
   * offers it on the latest turn only (`canResumeTurn`), when nothing is
   * pending, and never asks "already ran …" - no call runs again.
   */
  function resumeTurn(turnId: string) {
    const conn = connectionRef.current;
    const turn = turns.find((t) => t.id === turnId);
    if (
      !conn ||
      !turn?.userMessageId ||
      !canResumeTurn(turn) ||
      pending ||
      wsStatus !== "open" ||
      turns[turns.length - 1]?.id !== turnId
    )
      return;

    popupCountRef.current = 0;
    lastOriginalMessageRef.current = turn.userText;
    lastInvokedSkillIdRef.current = turn.skillId ?? null;
    lastUserMessageIdRef.current = turn.userMessageId;
    pauseWroteToolsRef.current = [];

    const newTurnId = newId();
    currentTurnIdRef.current = newTurnId;
    lastTurnIdRef.current = newTurnId;
    setTurns((prev) => [
      ...prev,
      {
        id: newTurnId,
        userText: turn.userText,
        traceEvents: [],
        responseText: "",
        errorDetail: null,
        status: "pending",
        persona: null,
        consentState: null,
        credentialState: null,
        skillId: turn.skillId ?? null,
        userMessageId: turn.userMessageId,
        isRetry: true,
      },
    ]);
    noteSend();
    conn.send(
      "",
      detailedViewRef.current,
      conversationIdRef.current ?? undefined,
      undefined,
      undefined,
      newTurnId,
      { debug: wantsDebug(), resumeOf: turn.userMessageId }
    );
  }

  /**
   * Continue: finish the cut-off answer of *turnId* — the latest
   * turn, finished and marked `cutOff` (`canContinue`). Sends `continue_of`
   * with the stored answer's id; the server asks the persona's model to carry
   * on where it stopped and streams the continuation, which `text_chunk`
   * appends to this SAME turn (it is `pending` meanwhile, remembering the text
   * it continues from). The closing `response` frame carries the whole
   * combined answer — and `cut_off` again if the model hit its limit once
   * more. A failure leaves the answer as it was, with the reason under it.
   */
  function continueTurn(turnId: string) {
    const conn = connectionRef.current;
    const turn = turns.find((t) => t.id === turnId);
    if (
      !conn ||
      !turn ||
      !canContinue(turn) ||
      pending ||
      wsStatus !== "open" ||
      turns[turns.length - 1]?.id !== turnId
    )
      return;

    popupCountRef.current = 0;
    currentTurnIdRef.current = turnId;
    lastTurnIdRef.current = turnId;
    setTurns((prev) =>
      prev.map((t) =>
        t.id === turnId
          ? {
              ...t,
              status: "pending",
              continuing: { base: t.responseText },
              continueError: undefined,
              suggestedPrompt: undefined,
              saveAsSuggestion: undefined,
            }
          : t
      )
    );
    noteSend();
    conn.send(
      "",
      detailedViewRef.current,
      conversationIdRef.current ?? undefined,
      undefined,
      undefined,
      turnId,
      { debug: wantsDebug(), continueOf: turn.messageId ?? undefined }
    );
  }

  /**
   * Every send (handleSend, retrySend, retryTurn): bumps the counter a
   * re-read checks, and drops any "last seen
   * alive" line — the server describes only the
   * latest prompt, which this send supersedes or re-runs.
   */
  function noteSend() {
    sendCountRef.current += 1;
    setSendCount(sendCountRef.current);
    setTurns((prev) =>
      prev.some((t) => t.lastSeenAlive)
        ? prev.map((t) => (t.lastSeenAlive ? { ...t, lastSeenAlive: undefined } : t))
        : prev
    );
  }

  /**
   * Show *messages* as the open conversation's turns - and, when the server
   * says a turn of it is queued or running (*active*), follow that
   * turn: it is the engine's current turn again, and the frames of the
   * `watch` this client sent finish it.
   */
  function applyHydratedTurns(messages: MessageOut[], active?: ActiveTurnOut | null) {
    const built = buildHydratedTurns(messages, Date.now(), active);
    const attachedIndex = built.findIndex((t) => t.attached && t.status === "pending");
    const attached = attachedIndex >= 0 ? built[attachedIndex] : undefined;
    undrawnActiveForRef.current =
      active && !attached && active.status !== "paused"
        ? (conversationIdRef.current ?? null)
        : null;
    currentTurnIdRef.current = attached ? attached.id : null;
    if (attached) {
      lastTurnIdRef.current = attached.id;
      // What arrived while the conversation was being read - the text
      // written so far, and the chunks after it - goes into the followed turn.
      let followed: Turn = attached;
      // A second read of the same running turn (the shell's own read of the
      // conversation lands after the engine's) builds it from scratch: the text
      // it already has on screen stays.
      const before = turnsRef.current.find(
        (t) => t.id === attached.id && t.attached && t.status === "pending"
      );
      if (before) {
        followed = {
          ...followed,
          ...((before.streamedChars ?? 0) > 0
            ? { responseText: before.responseText, streamedChars: before.streamedChars }
            : {}),
          heldChunks: before.heldChunks,
        };
      }
      const snapshot = pendingSnapshotRef.current;
      if (snapshot && (snapshot.turnId === null || snapshot.turnId === attached.id)) {
        followed = takeSnapshot(followed, snapshot.text);
      }
      for (const chunk of earlyChunksRef.current) {
        if (chunk.turnId === null || chunk.turnId === attached.id) {
          followed = takeChunk(followed, chunk.offset, chunk.content);
        }
      }
      // The progress line of the turn being followed - unless text
      // has begun (it replaces the line).
      const pendingProgress = pendingProgressRef.current;
      if (
        pendingProgress &&
        (pendingProgress.turnId === null || pendingProgress.turnId === attached.id) &&
        !followed.responseText
      ) {
        followed = { ...followed, progress: pendingProgress.progress };
      } else if (before?.progress) {
        followed = { ...followed, progress: before.progress };
      }
      earlyChunksRef.current = [];
      pendingSnapshotRef.current = null;
      pendingProgressRef.current = null;
      built[attachedIndex] = followed;
    }
    setTurns(built);
  }

  function hydrateTurns(messages: MessageOut[], active?: ActiveTurnOut | null) {
    applyHydratedTurns(messages, active);
  }

  /**
   * Paint turns the employee already saw (a cached conversation's
   * settled turns) while the fresh read is on its way. Nothing is in flight in
   * them, so there is no turn to follow; the read that follows hydrates over
   * them and owns any running turn.
   */
  function restoreTurns(restored: Turn[]) {
    currentTurnIdRef.current = null;
    setTurns(restored);
  }

  /**
   * A shell's own re-read of the open conversation ('):
   * call it when the fetch STARTS; the returned function hydrates the
   * fetched messages only if nothing was sent meanwhile — the same
   * `sendCountRef` guard the reconnect re-read uses — and returns whether
   * it did. A send that overtook the fetch is live: its own frames tell its
   * story, and the stored state is already behind it.
   */
  function beginHydrate(): (messages: MessageOut[], active?: ActiveTurnOut | null) => boolean {
    const sendsAtStart = sendCountRef.current;
    return (messages, active) => {
      if (sendCountRef.current !== sendsAtStart) return false;
      applyHydratedTurns(messages, active);
      return true;
    };
  }

  async function handleInlineConnect(consent: ConsentStatus) {
    await adapter.clearDeclinedConsent(consent.mcp_server_id);
    const original = lastOriginalMessageRef.current;
    if (!original) return;
    if (pauseWroteToolsRef.current.length > 0) {
      // The paused prompt already wrote — resending it would
      // repeat those writes unwarned. The decline is cleared, so asking
      // again opens the consent window.
      setTurns((prev) =>
        prev.map((t) =>
          t.status === "consent_declined" &&
          t.consentState?.type === "needs_consent" &&
          t.consentState.mcp_server_id === consent.mcp_server_id
            ? {
                ...t,
                consentState: { ...t.consentState, type: "consent_declined" },
                errorDetail: `Ask again to connect ${consent.mcp_server_name} and continue.`,
              }
            : t
        )
      );
      return;
    }
    popupCountRef.current = 0;
    retrySend(original);
  }

  /**
   * Sets the turn to `needs_credential` and disables input,
   * the same "pause this turn" shape `handleNeedsConsent` uses, but with
   * no popup/declined-consent bookkeeping: a credential form renders
   * inline immediately (see `CredentialForm` in @collhive/chat-ui), there is
   * no separate "previously declined" state to check first.
   */
  function handleNeedsCredential(turnId: string, credential: CredentialStatus) {
    currentTurnIdRef.current = null;
    setInputDisabled(true);
    setTurns((prev) =>
      prev.map((t) =>
        t.id === turnId
          ? { ...t, status: "needs_credential", credentialState: credential, progress: undefined }
          : t
      )
    );
  }

  /**
   * Submits the employee's credential for `mcpServerId` via
   * `PUT /api/me/tokens/{id}` (`setMyCredential`) and, on success, retries
   * the turn's original message — mirroring `handleNeedsConsent`'s
   * post-OAuth-popup success branch: the turn that raised the prompt is
   * REMOVED (`setTurns((prev) => prev.filter(...))`) before `retrySend`,
   * not merely left sitting in `needs_credential` — that status counts
   * toward `pending`, so leaving it behind made `canSend` false forever
   * after a successful submit. Returns an
   * error message string on failure (the form renders it and stays open,
   * the turn is left untouched) or `undefined` on success.
   */
  async function submitCredential(
    turnId: string,
    mcpServerId: string,
    credential: string
  ): Promise<string | undefined> {
    const client = clientRef.current;
    if (!client) return "Not connected — try again in a moment.";
    try {
      await client.setMyCredential(mcpServerId, credential);
    } catch (err) {
      return err instanceof Error ? err.message : "Could not save this credential.";
    }
    const original = lastOriginalMessageRef.current;
    currentTurnIdRef.current = null;
    setInputDisabled(false);
    if (pauseWroteToolsRef.current.length > 0) {
      // The paused prompt already wrote — no automatic resend;
      // the turn shows the same "Connected to X" line a late consent does.
      setTurns((prev) =>
        prev.map((t) =>
          t.id === turnId && t.credentialState
            ? {
                ...t,
                status: "consent_declined",
                credentialState: null,
                consentState: {
                  type: "consent_declined",
                  mcp_server_id: t.credentialState.mcp_server_id,
                  mcp_server_name: t.credentialState.mcp_server_name,
                  reason: "initial",
                  authorize_url: "",
                },
                errorDetail: `Connected to ${t.credentialState.mcp_server_name}. Ask again to continue.`,
              }
            : t
        )
      );
      return undefined;
    }
    setTurns((prev) => prev.filter((t) => t.id !== turnId));
    if (original) retrySend(original);
    return undefined;
  }

  /** Cancels a `needs_credential` prompt without saving anything. */
  function dismissCredentialPrompt(turnId: string) {
    setInputDisabled(false);
    setTurns((prev) =>
      prev.map((t) =>
        t.id === turnId ? { ...t, status: "error", errorDetail: "Connection cancelled." } : t
      )
    );
  }

  /** Drops *turnId*'s prompt — only the one with *requestId*, when given. */
  function clearToolLimitPrompt(turnId: string, requestId?: string) {
    setTurns((prev) =>
      prev.map((t) =>
        t.id === turnId &&
        t.toolLimitPrompt &&
        (requestId === undefined || t.toolLimitPrompt.requestId === requestId)
          ? { ...t, toolLimitPrompt: undefined, pausedFor: undefined }
          : t
      )
    );
  }

  /**
   * The employee's answer to the soft tool-call limit's pause:
   * Continue (`true`) or Stop here (`false`). Sends `tool_limit_reply` with the
   * prompt's `request_id` (it names the paused turn on the server), the turn id
   * and the conversation (so a late answer is told where the conversation is
   * now), then drops the prompt. The first answer from any device wins.
   */
  function answerToolLimitPrompt(turnId: string, shouldContinue: boolean) {
    const prompt = turnsRef.current.find((t) => t.id === turnId)?.toolLimitPrompt;
    if (!prompt) return;
    try {
      connectionRef.current?.sendRaw({
        type: "tool_limit_reply",
        request_id: prompt.requestId,
        turn_id: turnId,
        conversation_id: conversationIdRef.current,
        continue: shouldContinue,
      });
    } catch {
      // The socket is gone: the question stays stored, answerable on reconnect.
    }
    clearToolLimitPrompt(turnId, prompt.requestId);
  }

  /**
   * The employee's answer to the `ask_user` card, or Skip. Sends
   * `user_choice_reply` with the prompt's `request_id` (it names the paused turn
   * on the server), the turn id and the conversation (so a late answer is told
   * where the conversation is now), drops the card and shows it collapsed
   * ("You chose: …" / "No answer, skipped") - the same run resumes on the
   * server. The first answer from any device wins; the server checks the answer
   * against the question it stored.
   */
  function answerUserChoice(
    turnId: string,
    reply: {
      answer?: string[];
      otherText?: string | null;
      declined?: boolean;
      /** A secret question's typed value: sent once on the frame, never kept in a turn. */
      secretValue?: string;
    }
  ) {
    const prompt = turnsRef.current.find((t) => t.id === turnId)?.userChoicePrompt;
    if (!prompt) return;
    const declined = reply.declined === true;
    const answer = declined ? [] : (reply.answer ?? []);
    const otherText = declined ? null : reply.otherText?.trim() || null;
    try {
      connectionRef.current?.sendRaw({
        type: "user_choice_reply",
        request_id: prompt.requestId,
        turn_id: turnId,
        conversation_id: conversationIdRef.current,
        answer,
        other_text: otherText,
        declined,
        ...(prompt.secret && !declined ? { secret_value: reply.secretValue ?? "" } : {}),
      });
    } catch {
      // The socket is gone: the question stays stored, answerable on reconnect.
    }
    const card: UserChoiceCard = {
      question: prompt.question,
      options: prompt.options,
      multiple: prompt.multiple,
      allowOther: prompt.allowOther,
      outcome: declined ? "skipped" : "answered",
      answer,
      otherText,
      ...(prompt.secret ? { secret: prompt.secret } : {}),
      pendingRequestId: prompt.requestId,
    };
    setTurns((prev) =>
      prev.map((t) =>
        t.id === turnId && t.userChoicePrompt?.requestId === prompt.requestId
          ? {
              ...t,
              userChoicePrompt: undefined,
              pausedFor: undefined,
              userChoices: [...(t.userChoices ?? []), card],
            }
          : t
      )
    );
  }

  /**
   * The value of one secret of the turn's reveal box, from the owner-only
   * route. Never kept in a turn, the cache or a frame: the caller holds it only while it is
   * on screen. Rejects when the secret is gone (dismissed or past its 24 hours) or the
   * request fails.
   */
  async function revealSecret(turnId: string, secretId: string): Promise<string> {
    const turn = turnsRef.current.find((t) => t.id === turnId);
    const conversationId = conversationIdRef.current;
    const client = clientRef.current;
    if (!turn?.messageId || !conversationId || !client) throw new Error("no secret");
    const got = await client.revealMessageSecret(conversationId, turn.messageId, secretId);
    return got.value;
  }

  /**
   * Drop one secret of the turn's reveal box for good (the server clears
   * it); the box then reads "no longer available" once none is left.
   */
  async function dismissSecret(turnId: string, secretId: string): Promise<void> {
    const turn = turnsRef.current.find((t) => t.id === turnId);
    const conversationId = conversationIdRef.current;
    const client = clientRef.current;
    if (!turn?.messageId || !conversationId || !client) throw new Error("no secret");
    await client.dismissMessageSecret(conversationId, turn.messageId, secretId);
    setTurns((prev) =>
      prev.map((t) => {
        if (t.id !== turnId) return t;
        const left = (t.secrets ?? []).filter((s: TurnSecret) => s.id !== secretId);
        return {
          ...t,
          secrets: left.length > 0 ? left : undefined,
          secretsUnavailable: left.length === 0 ? true : t.secretsUnavailable,
        };
      })
    );
  }

  /**
   * The save-as chip's click: send its `request` as the employee's next
   * message, as if typed (the composer is left alone). The chip goes with the new turn
   * (it shows on the latest answer only).
   */
  function acceptSaveAs(turnId: string) {
    const request = turnsRef.current.find((t) => t.id === turnId)?.saveAsSuggestion?.request;
    if (!request) return;
    handleSend(request);
  }

  /**
   * A live view's own stream ended (the call is over): drop its entry now, so the state
   * matches what the view shows. Idempotent; a trace row may have dropped it already.
   */
  function endLiveView(turnId: string, callId: string): void {
    setTurns((prev) =>
      prev.map((t) =>
        t.id === turnId && t.liveViews?.some((v) => v.callId === callId)
          ? { ...t, liveViews: endToolLive(t.liveViews, callId) }
          : t
      )
    );
  }

  /**
   * The x on the save-as chip: hide it for that answer only. The server clears
   * the stored suggestion (so a reload does not bring it back); the model may suggest again
   * on a later answer.
   */
  async function dismissSaveAs(turnId: string): Promise<void> {
    const turn = turnsRef.current.find((t) => t.id === turnId);
    const conversationId = conversationIdRef.current;
    const client = clientRef.current;
    if (!turn?.messageId || !conversationId || !client) throw new Error("no suggestion");
    await client.dismissSaveAsSuggestion(conversationId, turn.messageId);
    setTurns((prev) =>
      prev.map((t) => (t.id === turnId ? { ...t, saveAsSuggestion: undefined } : t))
    );
  }

  /**
   * The employee's Approve or Decline of the tool card
   * (or Approve and don't ask again, `dontAskAgain`). Sends
   * `tool_confirm_reply` with the prompt's `request_id` (it names the paused turn
   * on the server), the turn id and the conversation (so a late answer is told
   * where the conversation is now), and drops the card - the same run resumes on
   * the server: an approved call runs, a declined one is reported to the model as
   * not run. The first answer from any device wins.
   */
  function respondToolConfirm(turnId: string, approved: boolean, dontAskAgain = false) {
    const prompt = turnsRef.current.find((t) => t.id === turnId)?.toolConfirmPrompt;
    if (!prompt) return;
    try {
      connectionRef.current?.sendRaw({
        type: "tool_confirm_reply",
        request_id: prompt.requestId,
        turn_id: turnId,
        conversation_id: conversationIdRef.current,
        approved,
        // Only the "Approve and don't ask again" button sets it; the
        // server honours it only on a card that offered it.
        ...(approved && dontAskAgain ? { dont_ask_again: true } : {}),
      });
    } catch {
      // The socket is gone: the card stays stored, answerable on reconnect.
    }
    setTurns((prev) =>
      prev.map((t) =>
        t.id === turnId && t.toolConfirmPrompt?.requestId === prompt.requestId
          ? { ...t, toolConfirmPrompt: undefined, pausedFor: undefined }
          : t
      )
    );
  }

  /**
   * The Dashboard's Approve / Decline of a paused tool card in ANY of the
   * employee's conversations: the same `tool_confirm_reply` frame, over the same
   * socket, as `respondToolConfirm` - so the server's ownership and claim checks,
   * the 24-hour expiry and the audit rows are the ones the conversation's own card
   * goes through. The server also subscribes this socket to the resumed turn; for
   * a conversation that is not the open one that subscription is dropped again
   * (the sidebar dots arrive on the user channel regardless).
   */
  function answerToolConfirmFor(
    conversationId: string,
    requestId: string,
    approved: boolean,
    dontAskAgain = false
  ) {
    const conn = connectionRef.current;
    try {
      conn?.sendRaw({
        type: "tool_confirm_reply",
        request_id: requestId,
        conversation_id: conversationId,
        approved,
        ...(approved && dontAskAgain ? { dont_ask_again: true } : {}),
      });
      if (conversationId !== conversationIdRef.current) {
        conn?.sendRaw({ type: "unwatch", conversation_id: conversationId });
      }
    } catch {
      // The socket is gone: the card stays stored, answerable on reconnect.
    }
  }

  /** Stop for any of the employee's conversations - the frame `stopTurn` sends. */
  function stopTurnFor(conversationId: string) {
    try {
      connectionRef.current?.sendRaw({ type: "stop", conversation_id: conversationId });
    } catch {
      // Not connected: the row's Stop shows only while the socket is open.
    }
  }

  function manualReconnect() {
    if (reconnectTimerRef.current !== null) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
    attemptsRef.current = 0;
    connectRef.current?.();
  }

  /**
   * Stop: the open conversation's queued or running turn. The
   * server cancels it wherever it runs; what is kept comes back as the
   * turn's closing frame - a stopped answer, or a stopped turn with Retry
   * (and Continue when tool calls were kept). Nothing happens when there is
   * no turn.
   */
  function stopTurn() {
    const conversationId = conversationIdRef.current;
    if (!conversationId) return;
    try {
      connectionRef.current?.sendRaw({ type: "stop", conversation_id: conversationId });
    } catch {
      // Not connected: the composer offers Stop only while it is open.
    }
  }

  /**
   * The owner has seen *conversationId*'s latest reply:
   * sets the seen marker and clears its sidebar dot on every device. Sent over
   * the socket when it is open, else over REST. Best effort: a failure leaves
   * the dot, which the next open clears.
   */
  function markSeen(conversationId: string) {
    const conn = connectionRef.current;
    if (wsStatus === "open" && conn) {
      try {
        conn.sendRaw({ type: "conversation_seen", conversation_id: conversationId });
        return;
      } catch {
        // The socket closed under us: fall through to REST.
      }
    }
    clientRef.current?.markConversationSeen(conversationId).catch(() => {});
  }

  /**
   * Tell the server which conversation this device's page shows and whether it is visible, so a
   * device that is looking at a conversation is not notified about it (phone and desktop
   * notifications). *device* is the id of this device's push subscription. Best effort, no reply.
   */
  function sendPresence(device: string, conversationId: string | null, visible: boolean) {
    const conn = connectionRef.current;
    if (wsStatus !== "open" || !conn) return;
    try {
      conn.sendRaw({ type: "presence", device, conversation_id: conversationId, visible });
    } catch {
      // The socket closed under us: the reconnect reports again.
    }
  }

  const pending = anyTurnInFlight(turns);
  const canStop = wsStatus === "open" && canStopTurns(turns) && !!openConversationId;
  const showToggle = viewMode === "default_on" || viewMode === "default_off";
  const canSend = wsStatus === "open" && !sendingBlocked(turns) && !inputDisabled;

  function patchAttachment(id: string, patch: Partial<PendingAttachment>) {
    setAttachments((prev) => prev.map((a) => (a.id === id ? { ...a, ...patch } : a)));
  }

  // Best-effort delete of an upload the composer no longer wants: the server counts pending uploads per user, so a removed chip must
  // free its place. Fire and forget; a failure is logged, never shown.
  function deleteUploadBestEffort(attachmentId: string) {
    const client = clientRef.current;
    if (!client) return;
    client.deleteAttachment(attachmentId).catch((err: unknown) => {
      if (err instanceof ApiError && err.status === 404) return; // already gone or bound
      console.warn("[useChatEngine] could not delete a pending upload", attachmentId, err);
    });
  }

  // Drop chips: stop an upload in flight (and delete it if it still lands),
  // delete the finished ones server-side.
  function discardChips(chips: PendingAttachment[]) {
    for (const chip of chips) {
      if (chip.state === "uploading") {
        removedChipsRef.current.add(chip.id);
        uploadAbortRef.current.get(chip.id)?.abort();
      } else if (chip.attachmentId) {
        deleteUploadBestEffort(chip.attachmentId);
      }
    }
  }

  // One upload through the HTTP route. A 429 (more than 3
  // uploads in flight) is retried with a short backoff, a bounded number of
  // times; every other failure becomes the chip's error.
  async function uploadOne(entry: PendingAttachment, maxBytes: number | null) {
    patchAttachment(entry.id, { state: "uploading", error: undefined, retryable: undefined });
    const abort = new AbortController();
    uploadAbortRef.current.set(entry.id, abort);
    try {
      for (let attempt = 0; ; attempt++) {
        const client = clientRef.current;
        if (!client) {
          patchAttachment(entry.id, {
            state: "error",
            error: "Not connected",
            retryable: true,
          });
          return;
        }
        try {
          const conversationId = conversationIdRef.current;
          const personaIds = selectedPersonaIdsRef.current;
          const done = await client.uploadAttachment(conversationId ?? null, entry.blob, {
            mediaType: entry.media_type,
            filename: entry.name,
            personaIds: conversationId || personaIds.length === 0 ? undefined : personaIds,
            signal: abort.signal,
          });
          if (removedChipsRef.current.has(entry.id)) {
            // Removed while it uploaded, and it landed anyway.
            deleteUploadBestEffort(done.attachment_id);
            return;
          }
          if (entry.sandboxOnly && !filePolicyRef.current.accepts) {
            patchAttachment(entry.id, {
              state: "error",
              attachmentId: done.attachment_id,
              error: NOT_ACCEPTED_WITHOUT_ENVIRONMENT,
              retryable: false,
            });
            return;
          }
          patchAttachment(entry.id, { state: "ready", attachmentId: done.attachment_id });
          return;
        } catch (err) {
          if (removedChipsRef.current.has(entry.id)) return;
          if (err instanceof ApiError && err.status === 429) {
            const delay = UPLOAD_429_RETRY_DELAYS_MS[attempt];
            if (delay !== undefined) {
              await new Promise((r) => setTimeout(r, delay));
              if (removedChipsRef.current.has(entry.id)) return;
              continue;
            }
          }
          const failure = uploadFailure(err, maxBytes);
          patchAttachment(entry.id, {
            state: "error",
            error: failure.message,
            retryable: failure.retryable,
          });
          return;
        }
      }
    } finally {
      uploadAbortRef.current.delete(entry.id);
    }
  }

  /**
   * The composer's accepted-files policy changed (the personas in play did):
   * a sandbox-only file the composer no longer accepts fails with a clear
   * chip error (no Retry; its server copy is kept so accepting again, or
   * removing it, still works); one it accepts again is restored.
   */
  function revalidateAttachments(policy: SandboxFilePolicy) {
    filePolicyRef.current = policy;
    setAttachments((prev) => {
      let changed = false;
      const next = prev.map((a) => {
        if (!a.sandboxOnly) return a;
        if (!policy.accepts && a.state === "ready") {
          changed = true;
          return {
            ...a,
            state: "error" as const,
            error: NOT_ACCEPTED_WITHOUT_ENVIRONMENT,
            retryable: false,
          };
        }
        if (policy.accepts && a.state === "error" && a.error === NOT_ACCEPTED_WITHOUT_ENVIRONMENT) {
          changed = true;
          return a.attachmentId
            ? { ...a, state: "ready" as const, error: undefined, retryable: undefined }
            : a;
        }
        return a;
      });
      return changed ? next : prev;
    });
  }

  /**
   * Add files to the composer and upload each at once. Returns the reason
   * the batch was refused (nothing is added then), or null.
   */
  function attachFiles(files: AttachableFile[], policy: SandboxFilePolicy): string | null {
    filePolicyRef.current = policy;
    const refusal = validateAttachableFiles(files, attachments.length, policy);
    if (refusal) return refusal;
    for (const f of files) {
      const mediaType = f.type || "application/octet-stream";
      const entry: PendingAttachment = {
        id: newId(),
        media_type: mediaType,
        name: f.name,
        size: f.size,
        blob: f.blob,
        state: "uploading",
        sandboxOnly: !isModelReadableType(mediaType),
      };
      setAttachments((prev) => [...prev, entry]);
      void uploadOne(entry, maxBytesFor(mediaType, policy));
    }
    return null;
  }

  function retryUpload(id: string, policy: SandboxFilePolicy) {
    filePolicyRef.current = policy;
    const entry = attachments.find((a) => a.id === id);
    if (!entry || entry.state !== "error") return;
    void uploadOne(entry, maxBytesFor(entry.media_type, policy));
  }

  function removeAttachment(id: string) {
    const chip = attachments.find((a) => a.id === id);
    if (chip) discardChips([chip]);
    setAttachments((prev) => prev.filter((a) => a.id !== id));
  }

  function clearAttachments() {
    discardChips(attachmentsRef.current);
    setAttachments([]);
  }

  // The suggestion offered in the empty composer — the latest
  // turn's, and only while that turn is the last one. Sending anything appends
  // a turn after it, which makes it stale; a failed or in-flight turn has none.
  const lastTurn = turns[turns.length - 1];
  const suggestedPrompt = lastTurn?.status === "done" ? (lastTurn.suggestedPrompt ?? null) : null;

  /**
   * The open conversation's rolling summary text, for the thread's
   * "Show summary". Rejects when there is no open conversation or no summary.
   */
  async function loadSummary(): Promise<string> {
    const client = clientRef.current;
    const id = conversationIdRef.current;
    if (!client || !id) throw new Error("No open conversation");
    return (await client.getConversationSummary(id)).text;
  }

  return {
    turns,
    suggestedPrompt,
    systemNotes,
    summaryVersion,
    loadSummary,
    inputText,
    setInputText,
    draft,
    draftError,
    draftAnnouncement,
    syncDraft,
    saveDraft,
    loadDraft,
    discardDraft,
    draftDiscarded: discardedDraft !== null,
    undoDiscardDraft,
    holdDiscardNotice,
    draftFocus,
    clearDraftFocus,
    attachments,
    attachFiles,
    retryUpload,
    removeAttachment,
    clearAttachments,
    revalidateAttachments,
    selectedPersonaIds,
    setSelectedPersonaIds,
    conversationPersonas,
    invokedSkill,
    setInvokedSkill,
    detailedView,
    setDetailedView,
    debugView,
    setDebugView,
    viewMode,
    wsStatus,
    disconnectReason,
    manualReconnect,
    inputDisabled,
    appDisplayName,
    welcomeMessage,
    me,
    canSend,
    pending,
    sendCount,
    showToggle,
    handleSend,
    signOut,
    handleInlineConnect,
    submitCredential,
    dismissCredentialPrompt,
    answerToolLimitPrompt,
    answerUserChoice,
    revealSecret,
    dismissSecret,
    acceptSaveAs,
    dismissSaveAs,
    endLiveView,
    respondToolConfirm,
    answerToolConfirmFor,
    stopTurnFor,
    stopTurn,
    canStop,
    markSeen,
    sendPresence,
    retryTurn,
    resumeTurn,
    continueTurn,
    popupCountRef,
    readyClient,
    hydrateTurns,
    restoreTurns,
    beginHydrate,
  } as const;
}

export type { ChatEngineOpts };
