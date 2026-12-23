import type { MessageOut } from "@collhive/types";
import { describe, expect, it } from "vitest";
import { buildHydratedTurns } from "./useChatEngine";

function message(over: Partial<MessageOut> & Pick<MessageOut, "sequence" | "role">): MessageOut {
  return {
    id: `m-${over.sequence}`,
    content: over.role === "user" ? "q" : "a",
    created_at: "2026-10-06T10:00:00Z",
    trace_events: [],
    is_error: false,
    is_clarification: false,
    images: [],
    automation_run_id: null,
    ...over,
  } as MessageOut;
}

describe("a copied answer's persona badge", () => {
  it("is the persona the server names on the message, with no trace rows", () => {
    const [turn] = buildHydratedTurns([
      message({ sequence: 1, role: "user" }),
      message({
        sequence: 2,
        role: "assistant",
        persona: { id: "p1", name: "Finance", icon_url: "https://example.test/f.png" },
      }),
    ]);
    expect(turn.persona).toEqual({
      name: "Finance",
      iconUrl: "https://example.test/f.png",
      description: null,
    });
  });

  it("is none when the persona is gone", () => {
    const [turn] = buildHydratedTurns([
      message({ sequence: 1, role: "user" }),
      message({ sequence: 2, role: "assistant", persona: null }),
    ]);
    expect(turn.persona).toBeNull();
  });
});
