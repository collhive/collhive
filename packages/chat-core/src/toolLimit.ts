import type { ToolLimitPausedPayload } from "@collhive/types";

/**
 * The soft tool-call limit's pause, as the employee sees it. One
 * copy for web, desktop and mobile.
 *
 * The server sends a `tool_limit_prompt` frame (at most once per answer) when
 * the assistant is about to make the call beyond the answer's soft limit; the
 * bubble asks inline whether to go on, and the reply goes back as a
 * `tool_limit_reply` frame. The turn is paused and
 * holds no task: the question has no time limit, is stored with the turn (shown
 * again after a reload or a restart) and is answered once, from any device.
 */

/** The question the bubble asks. */
export function toolLimitPromptText(callsMade: number): string {
  return `The assistant has made ${callsMade} tool call${callsMade === 1 ? "" : "s"} for this answer. Continue?`;
}

/**
 * A turn paused for a local tool while no
 * desktop app is connected. It resumes by itself when the app connects.
 */
export const NEEDS_DESKTOP_TEXT = "Needs your desktop — open the CollHive desktop app to continue";

/** The two answers, as the buttons read. */
export const TOOL_LIMIT_CONTINUE_LABEL = "Continue";
export const TOOL_LIMIT_STOP_LABEL = "Stop here";

/**
 * The Detailed view line for a `tool_limit_paused` trace row (following the
 * conventions): how the pause ended.
 */
export function describeToolLimitPaused(
  payload: Partial<ToolLimitPausedPayload> | null | undefined
): string {
  const n = payload?.calls_made;
  const head =
    typeof n === "number"
      ? `Paused after ${n} tool call${n === 1 ? "" : "s"}`
      : "Paused at the tool-call limit";
  if (payload?.outcome === "continue") return `${head} — you chose to continue`;
  if (payload?.outcome === "stop") return `${head} — you stopped here`;
  if (payload?.outcome === "timeout") return `${head} — no answer, stopped`;
  return head;
}
