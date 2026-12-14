/**
 * The Activity page's pure helpers. The server owns
 * every number (`GET /api/admin/platform/activity`); nothing here derives a
 * state or a threshold - the page shows what is happening, it never judges
 * it.
 */
import type { CallOut, ConnectionOut, CurrentStepOut, TurnOut } from "@collhive/types";
import { runningFor } from "@/lib/runningSandboxes";

/** The empty state of the turns table. */
export const NO_TURNS_MESSAGE = "No chat turns are running or queued.";

/** The error shown when no read has succeeded yet. */
export const ACTIVITY_NOT_LOADED_MESSAGE = "Could not read the platform activity.";

/** Information, not an error: why connections cannot be matched to processes. */
export function attributionNotice(reason: string | null): string {
  if (reason === "backend_pids_unmatched") {
    return "Connections can't be matched to processes (the database does not report which process owns each connection, a connection pooler is likely in front of it).";
  }
  return "Connections can't be matched to processes (a connection pooler is likely in front of the database).";
}

/** A duration in seconds: "12 s", "3 min", "1 h 2 min". */
export function secondsLabel(seconds: number | null | undefined): string {
  return seconds === null || seconds === undefined ? "—" : runningFor(seconds);
}

/** "Updated 4 s ago" - from the local clock, not the server's. */
export function updatedAgo(seconds: number): string {
  return seconds < 2 ? "Updated just now" : `Updated ${runningFor(seconds)} ago`;
}

const WAIT_REASON_LABEL: Record<string, string> = {
  capacity: "every chat slot is busy",
  user_limit: "the user's running-turns limit",
  no_runner: "no chat runner is running",
  tool_limit: "waiting for the user's answer (tool-call limit)",
  desktop: "waiting for the user's desktop app",
};

/** A turn's state with the reason it waits, when it does. */
export function turnStateLabel(turn: Pick<TurnOut, "state" | "wait_reason">): string {
  const state = turn.state.charAt(0).toUpperCase() + turn.state.slice(1);
  if (!turn.wait_reason) return state;
  return `${state} · ${WAIT_REASON_LABEL[turn.wait_reason] ?? turn.wait_reason}`;
}

/** "no heartbeat for 45 s" for a turn whose process stopped beating, else null. */
export function notLiveLabel(turn: Pick<TurnOut, "live" | "heartbeat_seconds">): string | null {
  if (turn.live) return null;
  return turn.heartbeat_seconds === null
    ? "no heartbeat"
    : `no heartbeat for ${secondsLabel(turn.heartbeat_seconds)}`;
}

/** "model: Claude · 12 s" / "tool: search on Docs · 40 s", or "—". */
export function currentStepLabel(step: CurrentStepOut | null): string {
  if (!step) return "—";
  const what =
    step.kind === "tool" && step.server_display_name
      ? `${step.name} on ${step.server_display_name}`
      : step.name;
  return `${step.kind}: ${what} · ${secondsLabel(step.seconds)}`;
}

/** A call in flight on a process: "tool: search on Docs · 40 s (turn · Ada, 1a2b3c4d)". */
export function callLabel(call: CallOut): string {
  const what =
    call.kind === "tool" && call.server_display_name
      ? `${call.name} on ${call.server_display_name}`
      : call.name;
  const kind = call.holder_kind.replaceAll("_", " ");
  // The holder's label is "chat turn" / "automation run": it only repeats the kind.
  const repeats = call.holder_label === "chat turn" || call.holder_label === "automation run";
  const holder = repeats ? kind : `${kind} ${call.holder_label}`;
  return `${call.kind}: ${what} · ${secondsLabel(call.seconds)} · ${holder}`;
}

/** Who holds a connection: a turn reads as its user and short conversation id. */
export function holderLabel(holder: ConnectionOut["holder"], turns: TurnOut[]): string {
  if (!holder) return "—";
  if (holder.kind === "turn") {
    if (holder.conversation_id) {
      const turn = turns.find((t) => t.conversation_id === holder.conversation_id);
      if (turn) return `turn · ${turn.user_display_name} · ${turn.conversation_short}`;
    } else if (holder.user_id) {
      // No conversation: never guess one of the user's turns, name only the user.
      const turn = turns.find((t) => t.user_id === holder.user_id);
      if (turn) return `turn · ${turn.user_display_name}`;
    }
  }
  return `${holder.kind} · ${holder.label}`;
}

/** The `by_state` counts for the connections header. */
export function byStateLabel(by: {
  active: number;
  idle: number;
  idle_in_transaction: number;
  idle_in_transaction_aborted: number;
  other: number;
}): string {
  return [
    `${by.active} active`,
    `${by.idle} idle`,
    `${by.idle_in_transaction} idle in transaction`,
    `${by.idle_in_transaction_aborted} aborted`,
    `${by.other} other`,
  ].join(" · ");
}

/** yes / no / — for a nullable boolean. */
export function yesNo(value: boolean | null): string {
  return value === null ? "—" : value ? "yes" : "no";
}
