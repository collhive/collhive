import type { ConversationActivity } from "@collhive/types";
import { lastSeenAliveNote } from "./lastSeenAlive";
import type { Turn } from "./types";

/**
 * The activity dot of ONE turn, derived from the turn's own state
 * (the conversation row's `activity` is null for the conversation on screen
 * once its end is seen, so it cannot be reused). It mirrors the server's
 * `_classify` (`backend/services/conversation_activity.py`), in this order:
 *
 * - a turn running elsewhere (`stillRunning`: a reload, another tab; the
 *   hydrated turn has `status: "done"`, so this comes FIRST) -> `busy` while
 *   its heartbeat is fresh, `failed` once stale - decided by
 *   `lastSeenAliveNote`, the rule behind the bubble's "Still working on another
 *   device or tab" / "This answer stopped" line, on the same ticking age
 *   (`ageMs`, from `useLastSeenAge`), so the two flip together;
 * - paused, or waiting for the employee: `pausedFor` (the soft tool-limit
 *   question, the desktop app), `toolLimitPrompt`, `needs_consent`,
 *   `needs_credential` -> `needs_input`;
 * - `pending` -> `busy`: running, queued (`waiting`), regenerating
 *   (`stream_reset`), recovering (`recovery`), a Continue streaming;
 * - `error` -> `stopped` when the user pressed Stop (`stopped`), else `failed`;
 * - `consent_declined` -> `stopped` (the employee chose not to connect);
 * - `done` -> `stopped` for an answer the employee stopped mid-text
 *   (`cutOffReason === "stopped"`, as the server), else `ready`.
 *
 * `ageMs` is the heartbeat's age now; omitted, it is computed from
 * `lastSeenAlive.readAt` and the clock.
 */
export function turnActivity(turn: Turn, ageMs?: number): ConversationActivity {
  if (turn.stillRunning) {
    const alive = turn.lastSeenAlive;
    if (!alive) return "busy";
    const age = ageMs ?? alive.ageMs + Math.max(0, Date.now() - alive.readAt);
    return lastSeenAliveNote(alive, age).running ? "busy" : "failed";
  }
  if (turn.status === "needs_consent" || turn.status === "needs_credential") return "needs_input";
  if (turn.status === "pending") {
    if (turn.pausedFor || turn.toolLimitPrompt || turn.userChoicePrompt || turn.toolConfirmPrompt)
      return "needs_input";
    return "busy";
  }
  if (turn.status === "error") return turn.stopped ? "stopped" : "failed";
  if (turn.status === "consent_declined") return "stopped";
  return turn.cutOffReason === "stopped" ? "stopped" : "ready";
}
