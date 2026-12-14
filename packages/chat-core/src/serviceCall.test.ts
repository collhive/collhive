import { describe, expect, it } from "vitest";
import { describeServiceCall, serviceCallDebugLogs } from "./serviceCall";

describe("describeServiceCall", () => {
  it("names the tool, the service and the outcome", () => {
    expect(
      describeServiceCall({ service: "Files", tool: "search", outcome: "ok", duration_ms: 12 })
    ).toBe("Service call: search on Files — completed");
  });

  it.each([
    ["tool_error", "the service reported an error"],
    ["credential_rejected", "your credential was refused"],
    ["crash", "failed with an internal error"],
    ["result_too_large", "result too large"],
    ["timeout", "timed out"],
    ["output_limit", "wrote too much output"],
    ["sandbox_destroyed", "its sandbox was lost"],
    ["start_failed", "could not start"],
    ["busy", "service busy"],
    ["refused", "no capacity to start"],
    ["files_refused", "its files were not delivered"],
    ["failed", "failed"],
    ["cancelled", "stopped"],
  ])("says %s in words", (outcome, words) => {
    expect(describeServiceCall({ service: "Files", tool: "t", outcome })).toBe(
      `Service call: t on Files — ${words}`
    );
  });

  it("copes with a missing or unknown part and never shows the admin part", () => {
    expect(describeServiceCall(undefined)).toBe("Service call: a tool — finished");
    expect(describeServiceCall({ tool: "t", outcome: "new_outcome" })).toBe(
      "Service call: t — finished"
    );
    const label = describeServiceCall({
      service: "Files",
      tool: "t",
      outcome: "crash",
      admin: { crash: { traceback: "SECRET TRACE" }, logs: ["SECRET LOG"] },
    } as never);
    expect(label).not.toContain("SECRET");
  });
});

describe("serviceCallDebugLogs", () => {
  it("returns the logs a DEBUG turn streamed, and a note when some were dropped", () => {
    expect(serviceCallDebugLogs({ debug: { logs: ["a", "b"] } })).toEqual(["a", "b"]);
    expect(serviceCallDebugLogs({ debug: { logs: ["a"], logs_dropped: 3 } })).toEqual([
      "a",
      "... 3 more lines dropped",
    ]);
    expect(serviceCallDebugLogs({ debug: { logs: [], logs_dropped: 1 } })).toEqual([
      "... 1 more line dropped",
    ]);
  });

  it("is empty without a debug part, and ignores anything that is not a line of text", () => {
    expect(serviceCallDebugLogs(undefined)).toEqual([]);
    expect(serviceCallDebugLogs({ service: "Files", tool: "t", outcome: "ok" })).toEqual([]);
    expect(serviceCallDebugLogs({ debug: { logs: "nope" } })).toEqual([]);
    expect(serviceCallDebugLogs({ debug: { logs: ["ok", 3, null, { x: 1 }] } })).toEqual(["ok"]);
    // The stored admin part is never read, even if it were present.
    expect(serviceCallDebugLogs({ admin: { logs: ["SECRET"] } } as never)).toEqual([]);
  });
});
