import { describe, expect, it } from "vitest";
import { describeProgress, progressFromWire } from "./describeProgress";

describe("describeProgress", () => {
  it("falls back to the app's generic wording with no progress", () => {
    expect(describeProgress(undefined, "Acme")).toBe("Acme is working…");
  });

  it.each([
    [{ kind: "routing" as const }, "Choosing who should answer…"],
    [{ kind: "routing_next" as const }, "Choosing the next persona…"],
    [{ kind: "thinking" as const }, "Thinking…"],
    [{ kind: "using_tool" as const, serverName: "Gmail" }, "Using Gmail…"],
    [{ kind: "reading_results" as const }, "Reading the results…"],
    [{ kind: "consulting" as const, personaName: "Finance" }, "Asking Finance…"],
  ])("maps %j", (progress, text) => {
    expect(describeProgress(progress, "Acme")).toBe(text);
  });

  it("never prints a missing name as 'undefined'", () => {
    expect(describeProgress({ kind: "using_tool" }, "Acme")).toBe("Using a tool…");
    expect(describeProgress({ kind: "consulting" }, "Acme")).toBe("Asking another persona…");
  });
});

describe("progressFromWire", () => {
  it("reads a frame or a turn_state object", () => {
    expect(progressFromWire({ kind: "using_tool", server_name: "Gmail" })).toEqual({
      kind: "using_tool",
      serverName: "Gmail",
    });
    expect(progressFromWire({ kind: "consulting", persona_name: "Finance" })).toEqual({
      kind: "consulting",
      personaName: "Finance",
    });
    expect(progressFromWire({ kind: "thinking", server_name: null })).toEqual({
      kind: "thinking",
    });
  });

  it("ignores nothing, null and a kind it does not know", () => {
    expect(progressFromWire(undefined)).toBeUndefined();
    expect(progressFromWire(null)).toBeUndefined();
    expect(progressFromWire({ kind: "dancing" })).toBeUndefined();
    expect(progressFromWire({})).toBeUndefined();
  });
});
