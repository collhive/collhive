import type { ConversationActivity, ConversationSummary } from "@collhive/types";

/**
 * The sidebar dot of a conversation and the user channel.
 *
 * `activity` comes from the conversations listing (derived from the database,
 * so it is right after a reload and on any device) and is then kept live by the
 * frames below, which the server sends to every chat socket of the owner. The
 * frames carry ids, the activity and a title, never message content.
 */

/** The screen-reader label of each dot (web, desktop and mobile alike). */
export const ACTIVITY_LABELS: Record<ConversationActivity, string> = {
  busy: "Working",
  needs_input: "Needs your input",
  ready: "Results ready",
  failed: "Failed",
  stopped: "Stopped",
};

/** Most urgent first: which state a persona's aggregate dot shows. */
export const ACTIVITY_PRECEDENCE: readonly ConversationActivity[] = [
  "busy",
  "needs_input",
  "failed",
  "ready",
  "stopped",
];

/** The most urgent activity among *rows* and how many rows are in it; null when none has one. */
export function aggregateActivity(
  rows: readonly { activity?: ConversationActivity | null }[]
): { activity: ConversationActivity; count: number } | null {
  for (const activity of ACTIVITY_PRECEDENCE) {
    const count = rows.reduce((n, r) => n + (r.activity === activity ? 1 : 0), 0);
    if (count > 0) return { activity, count };
  }
  return null;
}

/** The label of an aggregate dot: "Working — 2 conversations". */
export function aggregateActivityLabel(activity: ConversationActivity, count: number): string {
  return `${ACTIVITY_LABELS[activity]} — ${count} ${count === 1 ? "conversation" : "conversations"}`;
}

/** The dots that mean "a turn ended and you have not seen it yet": they clear
 * when the conversation is seen. `busy` and `needs_input` do not. */
export function isEndActivity(activity: ConversationActivity | null | undefined): boolean {
  return activity === "ready" || activity === "failed" || activity === "stopped";
}

export type UserChannelFrame =
  | {
      type: "conversation_activity";
      conversation_id: string;
      activity?: ConversationActivity | null;
    }
  | { type: "conversation_seen"; conversation_id: string }
  | { type: "conversation_added"; conversation_id: string }
  | { type: "conversation_renamed"; conversation_id: string; title: string }
  | { type: "conversation_title_updated"; conversation_id: string; title: string }
  | { type: "conversation_deleted"; conversation_id: string }
  /** An automation run of the owner started or finished (ids and status only). */
  | { type: "automation_run_state"; instance_id: string; run_id: string; status: string };

const USER_CHANNEL_TYPES: ReadonlySet<string> = new Set([
  "conversation_activity",
  "conversation_seen",
  "conversation_added",
  "conversation_renamed",
  "conversation_title_updated",
  "conversation_deleted",
  "automation_run_state",
]);

/** True for a frame of the user channel (it concerns the sidebar, never the
 * turn on screen). */
export function isUserChannelFrame(frame: {
  type?: string;
  conversation_id?: string;
  run_id?: string;
}): frame is UserChannelFrame {
  if (typeof frame.type !== "string" || !USER_CHANNEL_TYPES.has(frame.type)) return false;
  // An automation run's frame names a run, not a conversation.
  return frame.type === "automation_run_state"
    ? typeof frame.run_id === "string"
    : typeof frame.conversation_id === "string";
}

/** *rows* after one user-channel frame, for the frames that change a row in
 * place (a deletion removes it). `added` changes nothing here: the caller
 * refetches the list. Returns *rows* itself when nothing changed. */
export function applyUserChannelFrame<T extends ConversationSummary>(
  rows: T[],
  frame: UserChannelFrame
): T[] {
  switch (frame.type) {
    case "conversation_activity": {
      const activity = frame.activity ?? null;
      return mapRow(rows, frame.conversation_id, (c) =>
        (c.activity ?? null) === activity ? c : { ...c, activity }
      );
    }
    case "conversation_seen":
      return mapRow(rows, frame.conversation_id, (c) =>
        isEndActivity(c.activity) ? { ...c, activity: null } : c
      );
    case "conversation_renamed":
    case "conversation_title_updated":
      return mapRow(rows, frame.conversation_id, (c) =>
        c.title === frame.title ? c : { ...c, title: frame.title }
      );
    case "conversation_deleted":
      return rows.some((c) => c.id === frame.conversation_id)
        ? rows.filter((c) => c.id !== frame.conversation_id)
        : rows;
    default:
      return rows;
  }
}

function mapRow<T extends ConversationSummary>(rows: T[], id: string, change: (row: T) => T): T[] {
  let changed = false;
  const next = rows.map((c) => {
    if (c.id !== id) return c;
    const updated = change(c);
    if (updated !== c) changed = true;
    return updated;
  });
  return changed ? next : rows;
}

/**
 * The user-channel frames received lately, so a list that was read from the
 * server while they arrived can be brought up to date:
 * the response of a refetch reflects the server at some moment AFTER the
 * request left, so a frame that arrived in between (a dot for a conversation
 * the list did not hold yet, a newer state than the one the response carries)
 * is applied on top of it again, in order.
 */
export class FrameJournal {
  private seq = 0;
  private entries: { seq: number; frame: UserChannelFrame }[] = [];

  record(frame: UserChannelFrame): void {
    if (frame.type === "conversation_added") return;
    this.entries.push({ seq: ++this.seq, frame });
    if (this.entries.length > 200) this.entries.splice(0, this.entries.length - 200);
  }

  /** A position to read frames after (taken when a request starts). */
  mark(): number {
    return this.seq;
  }

  since(mark: number): UserChannelFrame[] {
    return this.entries.filter((e) => e.seq > mark).map((e) => e.frame);
  }
}

/** *rows* with *frames* applied in order. */
export function reapplyFrames<T extends ConversationSummary>(
  rows: T[],
  frames: UserChannelFrame[]
): T[] {
  return frames.reduce((acc, frame) => applyUserChannelFrame(acc, frame), rows);
}
