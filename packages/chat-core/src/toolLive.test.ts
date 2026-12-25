import { describe, expect, it } from "vitest";
import { applyToolLive, endToolLive } from "./toolLive";

const frame = {
  call_id: "a",
  tool: "browse",
  server_id: "s",
  server_kind: "service" as const,
  max_fps: 5,
  kinds: ["frame" as const],
  handle: "h",
};

describe("toolLive", () => {
  it("adds, replaces by call id and ends", () => {
    const one = applyToolLive(undefined, frame);
    expect(one).toEqual([
      {
        callId: "a",
        tool: "browse",
        serverId: "s",
        serverKind: "service",
        maxFps: 5,
        kinds: ["frame"],
        handle: "h",
      },
    ]);
    const again = applyToolLive(one, { ...frame, handle: "h2" });
    expect(again).toHaveLength(1);
    expect(again?.[0].handle).toBe("h2");
    expect(endToolLive(again, "zzz")).toBe(again);
    expect(endToolLive(again, "a")).toBeUndefined();
  });
  it("needs a call id and a handle", () => {
    expect(applyToolLive(undefined, { ...frame, handle: "" })).toBeUndefined();
    expect(applyToolLive(undefined, { ...frame, call_id: "" })).toBeUndefined();
  });
});
