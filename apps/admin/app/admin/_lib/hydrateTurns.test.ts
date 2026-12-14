/**
 * Turning the stored Assistant conversation back into turns: by role and
 * order, so a failed turn (a stored prompt with no reply) neither swallows nor hides the turns
 * after it, and files show where they showed live.
 */
import { describe, expect, it } from "vitest";
import { hydrateTurns } from "./hydrateTurns";

const file = (id: string, direction: "upload" | "download", extra = {}) => ({
  id,
  number: 1,
  token: "<attachment:1>",
  direction,
  name: `${id}.zip`,
  content_type: "application/zip",
  size: 10,
  expired: false,
  ...extra,
});

const msg = (id: string, role: "user" | "assistant", content: string, files = [] as unknown[]) => ({
  id,
  sequence: 0,
  role,
  content,
  agent_actions: null,
  draft_data: null,
  trace_events: null,
  files,
  created_at: "2026-01-01T00:00:00Z",
});

describe("hydrateTurns", () => {
  it("pairs a prompt with its reply", () => {
    const turns = hydrateTurns([msg("u1", "user", "hi"), msg("a1", "assistant", "hello")] as never);
    expect(turns).toHaveLength(1);
    expect(turns[0]).toMatchObject({
      id: "u1",
      userText: "hi",
      responseText: "hello",
      status: "done",
    });
  });

  it("keeps every turn after a failed one, which shows as unanswered", () => {
    const turns = hydrateTurns([
      msg("u1", "user", "export it", [file("kept", "download")]),
      msg("u2", "user", "try again"),
      msg("a2", "assistant", "Done."),
      msg("u3", "user", "thanks"),
      msg("a3", "assistant", "Welcome."),
    ] as never);
    expect(turns.map((t) => [t.id, t.status])).toEqual([
      ["u1", "error"],
      ["u2", "done"],
      ["u3", "done"],
    ]);
    expect(turns[0].errorDetail).toMatch(/no reply/i);
    expect(turns[1].responseText).toBe("Done.");
    expect(turns[2].responseText).toBe("Welcome.");
  });

  it("shows attached files above the message and files a failed turn produced under it", () => {
    const [failed] = hydrateTurns([
      msg("u1", "user", "import", [file("in", "upload"), file("out", "download")]),
    ] as never);
    expect(failed.userFiles?.map((f) => f.id)).toEqual(["in"]);
    expect(failed.files?.map((f) => f.id)).toEqual(["out"]);
  });

  it("puts an answered turn's produced files from its reply and keeps expiry", () => {
    const [turn] = hydrateTurns([
      msg("u1", "user", "export"),
      msg("a1", "assistant", "ok", [file("d", "download", { expired: true })]),
    ] as never);
    expect(turn.files?.map((f) => [f.id, f.expired])).toEqual([["d", true]]);
  });

  it("ignores a reply with no prompt before it", () => {
    expect(
      hydrateTurns([msg("a0", "assistant", "stray"), msg("u1", "user", "hi")] as never)
    ).toHaveLength(1);
  });
});
