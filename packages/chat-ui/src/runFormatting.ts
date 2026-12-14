/**
 * Shared date/status/token formatters for anything that renders one
 * `automation_runs` row's timing/outcome —
 * previously three independent copies (the former `DeliveryRow.tsx`,
 * `DeliveryThreadStrip.tsx`, `AutomationRunHistoryRow.tsx`), which had
 * already drifted: the SAME `AutomationRunStatus` value rendered as
 * "error" in one place and "failed" in another, several statuses lost
 * their human wording entirely in the newest copy, and a `running` row
 * painted the same error-red as a genuine failure. `formatStatusLabel`
 * here is the canonical, full closed-set version (mirrors
 * `AutomationRunStatus`, `backend/db/constants.py`) — every caller gets
 * the same wording and the same color for the same status, by
 * construction, rather than by convention.
 *
 * Every date formatter here is hand-built (not `toLocale*String`) so
 * weekday/day-month order and the 24-hour clock stay consistent across
 * locales/environments — the pre-existing convention this module now
 * centralizes rather than changes.
 */

import { MONTH_ABBREVIATIONS, pad2 } from "@collhive/chat-core";

export { pad2 };

const WEEKDAY_ABBREVIATIONS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
/** "Mon 24 Aug" — date only, no time (the former `DeliveryRow.tsx`'s own shape,
 * e.g. "Daily Digest — Mon 24 Aug"). */
export function formatRunDateOnly(runAt: string): string {
  const d = new Date(runAt);
  if (Number.isNaN(d.getTime())) return "";
  return `${WEEKDAY_ABBREVIATIONS[d.getDay()]} ${d.getDate()} ${MONTH_ABBREVIATIONS[d.getMonth()]}`;
}

/**
 * "Mon 24 Aug 09:00" (default) or "Mon 24 Aug · 09:00" (`separator: " · "`)
 * — date + 24-hour time. `DeliveryThreadStrip.tsx` and
 * `AutomationRunHistoryRow.tsx` draw the SAME date/time shape with a
 * DIFFERENT separator between the date and the time (a plain space vs. a middle dot) — previously two 50-line-duplicate local copies of
 * this exact function differing only in that one character. `separator`
 * parameterizes the one real difference instead of forking the whole
 * function a second time.
 */
export function formatRunDateTime(runAt: string, separator = " "): string {
  const d = new Date(runAt);
  if (Number.isNaN(d.getTime())) return "";
  const weekday = WEEKDAY_ABBREVIATIONS[d.getDay()];
  const datePart = `${d.getDate()} ${MONTH_ABBREVIATIONS[d.getMonth()]}`;
  const timePart = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  return `${weekday} ${datePart}${separator}${timePart}`;
}

/** A short, human status word — the closed `AutomationRunStatus` set
 * (`backend/db/constants.py`), never the raw value verbatim (`rbac_denied`
 * reads as "rbac denied", not shouted snake_case). Unrecognised values
 * (forward-compatible with a future status this module hasn't been taught
 * yet) render as-is. This is the CANONICAL, full 9-value mapping — every
 * caller must use this one, not a narrower local re-derivation, or the
 * exact drift this module exists to close reappears. */
export function formatStatusLabel(status: string): string {
  switch (status) {
    case "success":
      return "ok";
    case "rbac_denied":
      return "rbac denied";
    case "policy_blocked":
      return "policy blocked";
    case "clarification":
      return "needs clarification";
    case "autonomy_denied":
      return "autonomy denied";
    case "paused_reconsent":
      return "paused";
    case "error":
      return "error";
    case "running":
      return "running";
    default:
      return status;
  }
}

export function isOkStatus(status: string): boolean {
  return status === "success";
}

export function isRunningStatus(status: string): boolean {
  return status === "running";
}

/**
 * The status word's color token — three-way, not a binary ok/error: a
 * `running` row must read as neutral/in-progress, never the same
 * error-red as a genuine failure (the exact bug a
 * binary `isOkStatus` produces for "running", most likely to be SEEN
 * right after "Run now").
 */
export function runStatusColorToken(status: string): string {
  if (isOkStatus(status)) return "var(--color-success)";
  if (isRunningStatus(status)) return "var(--color-accent-text)";
  return "var(--color-error)";
}

/** "12.4k tokens", or null when the run dispatched no ai_step (no usage to
 * show) — never a misleading "0 tokens". */
export function formatTokenUsage(usage: Record<string, unknown> | null | undefined): string | null {
  if (!usage) return null;
  const input = typeof usage.input_tokens === "number" ? usage.input_tokens : 0;
  const output = typeof usage.output_tokens === "number" ? usage.output_tokens : 0;
  const total = input + output;
  if (total <= 0) return null;
  return total >= 1000 ? `${(total / 1000).toFixed(1)}k tokens` : `${total} tokens`;
}
