import { describe, expect, it } from "vitest";
import { refusalRunnerId, sandboxRunnerSettingsHref } from "./sandboxRefusal";
import { tabFromParam } from "./systemTabs";

describe("sandboxRunnerSettingsHref", () => {
  it("opens System → Sandbox runners with the runner's panel", () => {
    expect(sandboxRunnerSettingsHref("abc-1")).toBe(
      "/admin/system?tab=sandbox-runners&runner=abc-1"
    );
  });
});

describe("refusalRunnerId", () => {
  const refusal = (detail: unknown, status = 422) => ({ status, detail });
  it("reads the runner a 422 refusal names", () => {
    expect(refusalRunnerId(refusal({ code: "size_exceeds_runner", runner_id: "r1" }))).toBe("r1");
  });
  it("is null without a runner id, for another status, or for anything else", () => {
    expect(refusalRunnerId(refusal({ code: "size_exceeds_runner" }))).toBeNull();
    expect(refusalRunnerId(refusal({ runner_id: null }))).toBeNull();
    expect(refusalRunnerId(refusal({ runner_id: "r1" }, 409))).toBeNull();
    expect(refusalRunnerId(refusal([{ msg: "x" }]))).toBeNull();
    expect(refusalRunnerId(new Error("x"))).toBeNull();
    expect(refusalRunnerId(null)).toBeNull();
  });
});

describe("tabFromParam", () => {
  it("knows the System tabs and nothing else", () => {
    expect(tabFromParam("sandbox-runners")).toBe("sandbox-runners");
    expect(tabFromParam("chat-data")).toBe("chat-data");
    expect(tabFromParam("nope")).toBeNull();
    expect(tabFromParam("")).toBeNull();
    expect(tabFromParam(null)).toBeNull();
  });
});
