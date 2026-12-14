import type { LlmRetryingPayload } from "@collhive/types";
import { formatDuration } from "./duration";
import { describeRetryAttempt } from "./modelLabels";
import type { RetryWait, Turn } from "./types";

/**
 * The bubble's recovery line, one copy for web,
 * desktop and mobile.
 *
 * - `text`: what is shown. While a retry's wait runs it ticks — "Model busy
 *   — retrying in 1 min 20 s" — so the surface re-renders it once a second
 *   (`useCountdown`).
 * - `announce`: what assistive tech is told. Fixed for one retry (it changes
 *   only when a new `recovery` frame arrives), so a screen reader never
 *   reads the countdown every second. Equal to `text` when nothing ticks.
 * - `live`: the turn is pending (the larger line, announced); otherwise the
 *   quiet note a finished turn keeps.
 */
export type RecoveryNote = { text: string; announce: string; live: boolean };

export type RecoveryNoteOpts = {
  /**
   * The turn's details are shown (Detailed view, or the debug view on web):
   * the line names the model and the retry's numbers. Never pass true when
   * the employee may not see the trace — the frame carries no model name
   * then anyway.
   */
  detailsShown: boolean;
  /** Time left on `turn.retryWait`, in ms (`useCountdown`); 0 when none. */
  remainingMs: number;
};

/** The latest `llm_retrying` trace row's payload (present under Detailed view). */
function latestRetryRow(turn: Pick<Turn, "traceEvents">): LlmRetryingPayload | undefined {
  for (let i = turn.traceEvents.length - 1; i >= 0; i--) {
    const e = turn.traceEvents[i];
    if (e.event_type === "llm_retrying") return e.payload as unknown as LlmRetryingPayload;
  }
  return undefined;
}

/**
 * What the `recovery` frame itself said about this retry: its numbers and,
 * when the trace streams, the model's name. No `status_code` key — the
 * frame says nothing about the error, so the line leaves the reason out
 * rather than guessing "network error"; no name, no name.
 */
function frameFacts(wait: RetryWait): LlmRetryingPayload {
  return {
    model_name: wait.modelName ?? "",
    model_display_name: wait.modelName,
    attempt: wait.attempt,
    max_attempts: wait.maxAttempts,
    wait_ms: wait.waitMs,
  } as LlmRetryingPayload;
}

/**
 * The retry's facts for the visible details-on line: the trace row for this
 * attempt when it has arrived (it carries the status and the wait's
 * source), else what the frame said.
 */
function retryFacts(turn: Pick<Turn, "traceEvents">, wait: RetryWait): LlmRetryingPayload {
  const row = latestRetryRow(turn);
  if (row && row.attempt === wait.attempt && (row.wait_ms ?? row.retry_after_ms) === wait.waitMs) {
    return row;
  }
  return frameFacts(wait);
}

/**
 * What is announced is built from the `recovery`
 * frame alone — never from the trace row, which arrives just after it, nor
 * from the time left, nor from whether the answer has started — so it
 * changes only when a new retry's frame arrives, and is announced once.
 * The attempt is in it, so two retries with the same (fixed) wait are each
 * announced.
 */
function announced(wait: RetryWait, detailsShown: boolean): string {
  if (detailsShown) return describeRetryAttempt(frameFacts(wait));
  return `Model busy — retrying in ${formatDuration(wait.waitMs)} (attempt ${wait.attempt} of ${wait.maxAttempts})`;
}

export function recoveryNote(
  turn: Pick<Turn, "recovery" | "recoveryModel" | "retryWait" | "status" | "traceEvents">,
  { detailsShown, remainingMs }: RecoveryNoteOpts
): RecoveryNote | null {
  const live = turn.status === "pending";
  const plain = (text: string): RecoveryNote => ({ text, announce: text, live });
  if (turn.recovery === "fallback") {
    const name = detailsShown ? turn.recoveryModel : undefined;
    return plain(name ? `Switched to the backup model (${name})` : "Switched to the backup model");
  }
  if (turn.recovery !== "retrying") return null;
  if (!live) return plain("Model was busy — retried");
  const wait = turn.retryWait;
  if (!wait) return plain("Model busy — retrying…");
  // Once the answer has started (`ended`), no countdown — but the facts
  // stay, and so does what was announced.
  const left = !wait.ended && remainingMs > 0 ? formatDuration(remainingMs) : null;
  const announce = announced(wait, detailsShown);
  if (detailsShown) {
    const facts = describeRetryAttempt(retryFacts(turn, wait));
    return { text: left ? `${facts} — retrying in ${left}` : facts, announce, live };
  }
  return {
    text: left ? `Model busy — retrying in ${left}` : "Model busy — retrying…",
    announce,
    live,
  };
}
