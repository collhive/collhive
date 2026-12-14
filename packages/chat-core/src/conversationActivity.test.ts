import type { ConversationSummary } from "@collhive/types";
import { describe, expect, it } from "vitest";
import {
  ACTIVITY_LABELS,
  ACTIVITY_PRECEDENCE,
  aggregateActivity,
  aggregateActivityLabel,
  applyUserChannelFrame,
  isEndActivity,
  isUserChannelFrame,
} from "./conversationActivity";

function conv(id: string, over: Partial<ConversationSummary> = {}): ConversationSummary {
  return {
    id,
    created_at: "2026-10-01T00:00:00Z",
    last_message_at: "2026-10-01T00:00:00Z",
    message_count: 2,
    title: id,
    pinned: false,
    ...over,
  };
}

describe("the sidebar dots", () => {
  it("names every dot in words, for the screen reader", () => {
    expect(ACTIVITY_LABELS).toEqual({
      busy: "Working",
      needs_input: "Needs your input",
      ready: "Results ready",
      failed: "Failed",
      stopped: "Stopped",
    });
  });

  it("only the three end dots clear when the conversation is seen", () => {
    expect(["busy", "needs_input"].map((a) => isEndActivity(a as never))).toEqual([false, false]);
    expect(["ready", "failed", "stopped"].map((a) => isEndActivity(a as never))).toEqual([
      true,
      true,
      true,
    ]);
    expect(isEndActivity(null)).toBe(false);
    expect(isEndActivity(undefined)).toBe(false);
  });

  it("recognises the user channel's frames, and only those", () => {
    for (const type of [
      "conversation_activity",
      "conversation_seen",
      "conversation_added",
      "conversation_renamed",
      "conversation_title_updated",
      "conversation_deleted",
    ]) {
      expect(isUserChannelFrame({ type, conversation_id: "c" })).toBe(true);
    }
    // The sending socket's own first-turn frame is a different thing.
    expect(isUserChannelFrame({ type: "conversation_created", conversation_id: "c" })).toBe(false);
    expect(isUserChannelFrame({ type: "title_updated", conversation_id: "c" })).toBe(false);
    expect(isUserChannelFrame({ type: "conversation_activity" })).toBe(false);
  });

  it("sets the dot of one row from a conversation_activity frame", () => {
    const rows = [conv("a"), conv("b")];
    const next = applyUserChannelFrame(rows, {
      type: "conversation_activity",
      conversation_id: "a",
      activity: "busy",
    });
    expect(next.map((c) => c.activity ?? null)).toEqual(["busy", null]);
    expect(next[1]).toBe(rows[1]);
    const cleared = applyUserChannelFrame(next, {
      type: "conversation_activity",
      conversation_id: "a",
      activity: null,
    });
    expect(cleared[0].activity).toBeNull();
  });

  it("returns the same array when a frame changes nothing", () => {
    const rows = [conv("a", { activity: "busy" })];
    expect(
      applyUserChannelFrame(rows, {
        type: "conversation_activity",
        conversation_id: "a",
        activity: "busy",
      })
    ).toBe(rows);
    expect(
      applyUserChannelFrame(rows, {
        type: "conversation_activity",
        conversation_id: "elsewhere",
        activity: "ready",
      })
    ).toBe(rows);
  });

  it("seen clears an end dot but not a busy or waiting one", () => {
    const rows = [
      conv("ready", { activity: "ready" }),
      conv("failed", { activity: "failed" }),
      conv("stopped", { activity: "stopped" }),
      conv("busy", { activity: "busy" }),
      conv("needs", { activity: "needs_input" }),
    ];
    let next = rows;
    for (const c of rows) {
      next = applyUserChannelFrame(next, { type: "conversation_seen", conversation_id: c.id });
    }
    expect(next.map((c) => c.activity ?? null)).toEqual([null, null, null, "busy", "needs_input"]);
  });

  it("retitles on a rename or a generated title, and drops a deleted row", () => {
    const rows = [conv("a"), conv("b")];
    const renamed = applyUserChannelFrame(rows, {
      type: "conversation_renamed",
      conversation_id: "a",
      title: "Mine",
    });
    expect(renamed[0].title).toBe("Mine");
    const titled = applyUserChannelFrame(renamed, {
      type: "conversation_title_updated",
      conversation_id: "b",
      title: "Generated",
    });
    expect(titled.map((c) => c.title)).toEqual(["Mine", "Generated"]);
    const deleted = applyUserChannelFrame(titled, {
      type: "conversation_deleted",
      conversation_id: "a",
    });
    expect(deleted.map((c) => c.id)).toEqual(["b"]);
  });

  it("leaves the rows alone for a conversation added elsewhere (the caller refetches)", () => {
    const rows = [conv("a")];
    expect(
      applyUserChannelFrame(rows, { type: "conversation_added", conversation_id: "new" })
    ).toBe(rows);
  });
});

describe("the persona aggregate", () => {
  const rows = (...activities: (string | null | undefined)[]) =>
    activities.map((a) => ({ activity: a as never }));

  it("orders the states most urgent first", () => {
    expect(ACTIVITY_PRECEDENCE).toEqual(["busy", "needs_input", "failed", "ready", "stopped"]);
  });

  it("is the most urgent state present, with the count of rows in that state", () => {
    expect(
      aggregateActivity(rows("stopped", "ready", "failed", "needs_input", "busy", "busy"))
    ).toEqual({
      activity: "busy",
      count: 2,
    });
    expect(aggregateActivity(rows("stopped", "ready", "failed", "needs_input"))).toEqual({
      activity: "needs_input",
      count: 1,
    });
    expect(aggregateActivity(rows("stopped", "ready", "failed"))).toEqual({
      activity: "failed",
      count: 1,
    });
    expect(aggregateActivity(rows("stopped", "ready", "ready"))).toEqual({
      activity: "ready",
      count: 2,
    });
    expect(aggregateActivity(rows(null, "stopped"))).toEqual({ activity: "stopped", count: 1 });
  });

  it("is null when no row has an activity", () => {
    expect(aggregateActivity([])).toBeNull();
    expect(aggregateActivity(rows(null, undefined))).toBeNull();
  });

  it("labels the state with the count, singular for one", () => {
    expect(aggregateActivityLabel("busy", 2)).toBe("Working — 2 conversations");
    expect(aggregateActivityLabel("ready", 1)).toBe("Results ready — 1 conversation");
  });
});
