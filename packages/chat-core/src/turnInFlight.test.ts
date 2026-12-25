import { describe, expect, it } from "vitest";
import { sendingBlocked } from "./turnInFlight";
import type { Turn } from "./types";

const turn = (patch: Partial<Turn>) => ({ id: "t", status: "pending", ...patch }) as Turn;

describe("sendingBlocked (the Dashboard's read hold too)", () => {
  it("is false with nothing in flight", () => {
    expect(sendingBlocked([])).toBe(false);
    expect(sendingBlocked([turn({ status: "done" })])).toBe(false);
  });

  it("is true while an answer is being written", () => {
    expect(sendingBlocked([turn({})])).toBe(true);
  });

  it("is false when every turn in flight is paused on the employee", () => {
    for (const pausedFor of ["tool_limit", "desktop", "user_choice", "tool_confirm"] as const) {
      expect(sendingBlocked([turn({ pausedFor })])).toBe(false);
    }
  });

  it("is true when one turn is paused and another is still running", () => {
    expect(sendingBlocked([turn({ pausedFor: "tool_confirm" }), turn({ id: "u" })])).toBe(true);
  });
});
