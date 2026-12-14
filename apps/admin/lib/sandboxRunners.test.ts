import { describe, expect, it } from "vitest";
import {
  inUseText,
  moveConfirmText,
  runnerConflictOf,
  runnerFormErrors,
  runnerHealth,
} from "./sandboxRunners";

const inUse = (environments: number, services: number) => ({
  environments,
  services,
  live_sessions: 0,
  live_containers: 0,
});

describe("inUseText", () => {
  it("counts environments and services, with the right plural", () => {
    expect(inUseText(inUse(3, 2))).toBe("3 environments, 2 services");
    expect(inUseText(inUse(1, 1))).toBe("1 environment, 1 service");
    expect(inUseText(inUse(0, 2))).toBe("2 services");
    expect(inUseText(inUse(0, 0))).toBe("Not in use");
  });
});

describe("runnerHealth", () => {
  it("says OK with when it was checked, or shows the error, or says it was never checked", () => {
    const now = new Date().toISOString();
    expect(runnerHealth({ check_ok: true, checked_at: now, check_error: null })).toMatchObject({
      ok: true,
      text: "OK · checked just now",
    });
    expect(
      runnerHealth({ check_ok: false, checked_at: now, check_error: "Connection refused" })
    ).toMatchObject({ ok: false, text: "Connection refused", title: expect.any(String) });
    expect(runnerHealth({ check_ok: null, checked_at: null, check_error: null })).toMatchObject({
      ok: null,
      text: "Not checked yet",
    });
  });
});

describe("runnerFormErrors", () => {
  it("places a taken name on the name field and a refusal on the field it names", () => {
    expect(
      runnerFormErrors({ status: 409, detail: { code: "display_name_taken", message: "x" } }, "f")
    ).toEqual({ name: expect.stringMatching(/already exists/) });
    const refusal = (field: string | null) => ({
      status: 422,
      detail: { code: "c", field, message: "nope" },
    });
    expect(runnerFormErrors(refusal("base_url"), "f")).toEqual({ url: "nope" });
    expect(runnerFormErrors(refusal("tls_ca"), "f")).toEqual({ ca: "nope" });
    expect(runnerFormErrors(refusal("token"), "f")).toEqual({ token: "nope" });
    expect(runnerFormErrors(refusal("display_name"), "f")).toEqual({ name: "nope" });
    expect(runnerFormErrors(new Error("boom"), "f")).toEqual({ general: "boom" });
  });
});

describe("runnerConflictOf", () => {
  it("reads a 409 detail, and nothing else", () => {
    const detail = {
      code: "runner_in_use",
      message: "In use",
      records: [{ kind: "environment", id: "e1", display_name: "Py" }],
      more: 2,
      unreleased: 1,
      can_force: true,
    };
    expect(runnerConflictOf({ status: 409, detail })).toMatchObject({
      code: "runner_in_use",
      more: 2,
      can_force: true,
    });
    expect(runnerConflictOf({ status: 409, detail: "plain" })).toBeNull();
    expect(runnerConflictOf({ status: 422, detail })).toBeNull();
  });
});

describe("moveConfirmText", () => {
  it("uses the UX wording, with kept processes only when the record keeps some", () => {
    expect(moveConfirmText("Py", "Berlin", false)).toBe(
      "Move Py to Berlin? Its running sessions end now, and its image is built again on Berlin before the next call."
    );
    expect(moveConfirmText("Svc", "Berlin", true)).toBe(
      "Move Svc to Berlin? Its running sessions and kept processes end now, and its image is built again on Berlin before the next call."
    );
  });
});
