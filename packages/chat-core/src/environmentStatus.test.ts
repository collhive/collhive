import { describe, expect, it } from "vitest";
import { applyEnvironmentStatus, environmentLine } from "./environmentStatus";

describe("environmentLine", () => {
  it("names the environment while it starts", () => {
    expect(environmentLine({ key: "Blender", environment: "Blender", state: "starting" })).toBe(
      "Starting «Blender» environment…"
    );
  });
  it("shows the failure's message", () => {
    expect(
      environmentLine({
        key: "Blender",
        environment: "Blender",
        state: "failed",
        message: "No room.",
      })
    ).toBe("No room.");
  });
  it("falls back to a short sentence when a failure has no message", () => {
    expect(environmentLine({ key: "B", environment: "Blender", state: "failed" })).toBe(
      "The «Blender» environment couldn't start."
    );
  });
});

describe("applyEnvironmentStatus", () => {
  it("ignores an unknown state", () => {
    const frame = { environment: "A", state: "weird" } as unknown as Parameters<
      typeof applyEnvironmentStatus
    >[1];
    expect(applyEnvironmentStatus(undefined, frame)).toBeUndefined();
  });
  it("restarting a failed environment replaces its note", () => {
    const failed = applyEnvironmentStatus(undefined, {
      environment: "A",
      state: "failed",
      message: "x",
    });
    expect(applyEnvironmentStatus(failed, { environment: "A", state: "starting" })).toEqual([
      { key: "A", environment: "A", state: "starting" },
    ]);
  });
  it("keys on the id and falls back to the display name", () => {
    const one = applyEnvironmentStatus(undefined, {
      environment_id: "x",
      environment: "A",
      state: "starting",
    });
    expect(one?.[0].key).toBe("x");
    expect(
      applyEnvironmentStatus(undefined, { environment: "A", state: "starting" })?.[0].key
    ).toBe("A");
  });
});
