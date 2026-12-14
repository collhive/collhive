/** Pure helpers behind the Running sandboxes page. */
import { describe, expect, it } from "vitest";
import {
  durationLabel,
  ENDED_REASON_LABEL,
  endedReasonLabel,
  formatBytes,
  limitLabel,
  percentOf,
  runningFor,
  SANDBOX_POLL_BACKOFF_MAX_MS,
  SANDBOX_POLL_INTERVAL_MS,
  sandboxEnd,
  sandboxName,
  sandboxPollDelay,
  sandboxViewHref,
  stopLabel,
  untilLabel,
} from "./runningSandboxes";

const NOW = Date.parse("2026-10-18T12:00:00Z");
const at = (minutes: number) => new Date(NOW + minutes * 60_000).toISOString();

describe("sandboxPollDelay", () => {
  it("is the interval with no failures, doubles per failure and is capped at 60 s", () => {
    expect(sandboxPollDelay(0)).toBe(10_000);
    expect(sandboxPollDelay(1)).toBe(20_000);
    expect(sandboxPollDelay(2)).toBe(40_000);
    expect(sandboxPollDelay(3)).toBe(60_000);
    expect(sandboxPollDelay(20)).toBe(SANDBOX_POLL_BACKOFF_MAX_MS);
    expect(SANDBOX_POLL_BACKOFF_MAX_MS).toBe(60_000);
    expect(SANDBOX_POLL_INTERVAL_MS).toBe(10_000);
  });
});

describe("untilLabel", () => {
  it.each([
    [-5, "any moment"],
    [0, "any moment"],
    [1, "in 1 minute"],
    [12, "in 12 minutes"],
    [59, "in 59 minutes"],
    [60, "in 1 hour"],
    [120, "in 2 hours"],
    [24 * 60, "in 1 day"],
    [3 * 24 * 60, "in 3 days"],
  ])("%i minutes ahead reads %s", (minutes, label) => {
    expect(untilLabel(at(minutes), NOW)).toBe(label);
  });
});

describe("sandboxEnd", () => {
  it("is the idle expiry when it comes first, the lifetime expiry otherwise", () => {
    expect(sandboxEnd({ idle_expires_at: at(5), lifetime_expires_at: at(90) })).toEqual({
      at: at(5),
      because: "idle",
    });
    expect(sandboxEnd({ idle_expires_at: at(14), lifetime_expires_at: at(3) })).toEqual({
      at: at(3),
      because: "lifetime",
    });
  });

  it("prefers idle on a tie", () => {
    expect(sandboxEnd({ idle_expires_at: at(7), lifetime_expires_at: at(7) }).because).toBe("idle");
  });
});

describe("stopLabel", () => {
  const user = { id: "u", email: "a@x.io", display_name: "Ada" };
  it("names the environment, the user and the start time without doubling 'sandbox'", () => {
    const base = { user, started_at: "2026-10-18T10:42:00Z" };
    expect(sandboxName("Python sandbox")).toBe("Python sandbox");
    expect(sandboxName("Blender")).toBe("Blender sandbox");
    expect(stopLabel({ ...base, environment: { id: "e", display_name: "Blender" } })).toMatch(
      /^Stop the Blender sandbox of Ada, started \d{1,2}:\d{2}/
    );
    expect(
      stopLabel({ ...base, environment: { id: "e", display_name: "Python sandbox" } })
    ).not.toContain("sandbox sandbox");
  });
});

describe("the View page helpers", () => {
  it("words every end reason the backend knows, and passes an unknown one through", () => {
    for (const reason of [
      "session_end",
      "idle",
      "lifetime",
      "force_stopped",
      "conversation_deleted",
      "run_finished",
      "start_failed",
      "gone",
      "environment_deleted",
      "admin_stopped",
    ]) {
      expect(ENDED_REASON_LABEL[reason]).toBeTruthy();
    }
    expect(endedReasonLabel("admin_stopped")).toBe("An administrator stopped it");
    expect(endedReasonLabel("brand_new")).toBe("brand_new");
    expect(endedReasonLabel(null)).toBe("Unknown");
  });

  it("formats sizes, limits, running times and durations", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(300 * 1024 * 1024)).toBe("300 MB");
    expect(formatBytes(2 * 1024 ** 3)).toBe("2.0 GB");
    expect(limitLabel(900)).toBe("15 minutes");
    expect(limitLabel(60)).toBe("1 minute");
    expect(limitLabel(7200)).toBe("2 hours");
    expect(limitLabel(90)).toBe("90 seconds");
    expect(runningFor(42)).toBe("42 s");
    expect(runningFor(125)).toBe("2 min");
    expect(runningFor(3700)).toBe("1 h 1 min");
    expect(runningFor(3 * 86400 + 2 * 3600)).toBe("3 d 2 h");
    expect(durationLabel(25)).toBe("25 ms");
    expect(durationLabel(1250)).toBe("1.3 s");
  });

  it("clamps a meter to 0-100 and links to the View page", () => {
    expect(percentOf(50, 200)).toBe(25);
    expect(percentOf(500, 200)).toBe(100);
    expect(percentOf(1, 0)).toBe(0);
    expect(sandboxViewHref("abc")).toBe("/admin/tools/environments/sandboxes/abc");
  });
});
