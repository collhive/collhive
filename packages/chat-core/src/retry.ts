import type { Turn } from "./types";

/**
 * Whether ↻ Retry may be offered on this turn (the caller adds
 * "latest turn only" and "disabled while any turn is pending"): a failed
 * turn whose error is retryable, or a turn left at "Connected to X. Ask
 * again to continue." — both only when the stored prompt's id is known.
 *
 * Also an answer cut off by the model's output limit, while the
 * server says the prompt may be re-run (`retryable`: from the `response`
 * frame's `cut_off`, or `MessageOut.retry.allowed` on reload). The turn did
 * not fail, so it stays "done" with its partial text; a retry adds a new
 * attempt under the same prompt, the partial staying above as the record
 * (the server counts a cut-off answer as unanswered — `retry_eligibility`).
 */
export function canOfferRetry(turn: Turn): boolean {
  if (!turn.userMessageId) return false;
  if (turn.status === "error") return turn.retryable === true;
  if (turn.status === "done") return turn.cutOff === true && turn.retryable === true;
  return turn.status === "consent_declined" && turn.consentState?.type === "consent_declined";
}

/**
 * Whether Continue may be offered on this turn (the caller adds
 * "latest turn only" and "disabled while any turn is pending"): a finished,
 * cut-off answer whose stored message id is known. The server refuses it
 * anyway unless that message is still the conversation's latest and still
 * cut off.
 */
export function canContinue(turn: Turn): boolean {
  return (
    turn.status === "done" &&
    turn.cutOff === true &&
    turn.cutOffReason !== "context_window" &&
    // Nothing to finish from an answer that cannot be read.
    turn.responseUnreadable !== true &&
    !!turn.messageId
  );
}

/**
 * Whether Continue may be offered on this FAILED turn (the caller
 * adds "latest turn only" and "disabled while any turn is pending"): the error
 * is retryable, the server kept the tool calls the attempt made
 * (`can_continue`), and the stored prompt's id is known. It shows next to ↻
 * Retry; a turn that made no tool call offers Retry alone.
 */
export function canResumeTurn(turn: Turn): boolean {
  return (
    turn.status === "error" &&
    turn.retryable === true &&
    turn.canResume === true &&
    !!turn.userMessageId
  );
}

/** The note under a cut-off answer, one copy for web, desktop and mobile. */
export const CUT_OFF_NOTE = "This answer was cut off — the model reached its length limit.";

/**
 * The note under an answer the model stopped because the
 * CONVERSATION filled its context window (`cut_off_reason: "context_window"`):
 * Continue would hit the same wall, so only ↻ Retry is offered.
 */
export const CUT_OFF_CONTEXT_NOTE =
  "This answer was cut off — the conversation is too long for the model to finish it. Start a new conversation, or ask your administrator for a model with a larger context.";

/**
 * The note under an answer the user stopped while it was being
 * written: not a failure, so it does not say "cut off". Continue and ↻ Retry
 * follow, as under a cut-off answer.
 */
export const STOPPED_ANSWER_NOTE = "You stopped this answer";

/** What a stopped-between-tool-calls turn says (the server's reply text). */
export const STOPPED_TURN_DETAIL = "You stopped this turn.";

/** The note for a cut-off answer of the given kind (a missing kind is a length cut-off). */
export function cutOffNote(reason?: "length" | "context_window" | "stopped" | null): string {
  if (reason === "stopped") return STOPPED_ANSWER_NOTE;
  return reason === "context_window" ? CUT_OFF_CONTEXT_NOTE : CUT_OFF_NOTE;
}

/** The bubble line of a turn the server holds in its queue. */
export const WAITING_TO_START = "Waiting to start…";
export const WAITING_FOR_OTHER_CONVERSATIONS = "Waiting for your other conversations to finish";
/** No chat runner is alive - the prompt stays queued. */
export const WAITING_FOR_SERVER = "Waiting for the server to start your turn";

export function waitingLabel(
  waiting: "starting" | "capacity" | "user_limit" | "no_runner"
): string {
  if (waiting === "user_limit") return WAITING_FOR_OTHER_CONVERSATIONS;
  if (waiting === "no_runner") return WAITING_FOR_SERVER;
  return WAITING_TO_START;
}

/**
 * Whether Stop may be offered: the latest turn is running or
 * queued on the server (a turn paused for a consent or a credential has
 * ended there). The composer then shows Stop in place of Send.
 */
export function canStopTurns(turns: Turn[]): boolean {
  return turns[turns.length - 1]?.status === "pending";
}

// The characters of scripts written with spaces between words (Latin with its
// accented range, Greek, Cyrillic, digits) and the punctuation that ends a
// word or a clause. `backend/services/_conversations_persistence.py` spells the
// same two sets.
const WORD_CHARS = "A-Za-z0-9\u00c0-\u024f\u0370-\u03ff\u0400-\u04ff";
const STARTS_A_WORD = new RegExp(`^[${WORD_CHARS}]`);
const ENDS_A_WORD = new RegExp(`[${WORD_CHARS}.,;:!?)\\]}"'%\u00bb\u201d\u2019]$`);

/**
 * How a Continue's text joins the answer it continues. The same
 * rule as the server's `join_continuation` (which produces the stored text the
 * closing `response` frame carries): one space is inserted when the partial
 * ends in a word character or a closing punctuation mark and the continuation
 * starts with a letter or digit of a script written with spaces — a model that
 * starts the next word without its leading space would otherwise glue it to
 * the last one. Nothing is inserted after whitespace, an opening bracket, a
 * dash or a markdown mark, before punctuation or whitespace, or around CJK
 * text. A cut in the middle of a word cannot be told from a cut at the end of
 * one, so that rare split reads as two words.
 */
export function joinContinuation(partial: string, continuation: string): string {
  if (partial && continuation && ENDS_A_WORD.test(partial) && STARTS_A_WORD.test(continuation)) {
    return `${partial} ${continuation}`;
  }
  return partial + continuation;
}
