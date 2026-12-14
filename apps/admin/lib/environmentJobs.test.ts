/**
 * The pure helpers behind the "Image and test" card.
 */
import { describe, expect, it } from "vitest";
import {
  checkKindLabel,
  ENVIRONMENT_JOB_POLL_BACKOFF_MAX_MS,
  ENVIRONMENT_JOB_POLL_INTERVAL_MS,
  ENVIRONMENT_JOB_POLL_MAX_ATTEMPTS,
  ENVIRONMENT_JOB_POLL_MAX_MS,
  imageBadge,
  isJobActive,
  isOlder,
  jobAnnouncement,
  jobButtonLabel,
  jobDuration,
  jobOutcome,
  jobPollDelay,
  testBadge,
} from "./environmentJobs";

describe("environment job helpers", () => {
  it("polls every 2 s, for up to 40 minutes (a test may wait out a 30-minute build first)", () => {
    expect(ENVIRONMENT_JOB_POLL_INTERVAL_MS).toBe(2_000);
    expect(ENVIRONMENT_JOB_POLL_MAX_MS).toBe(40 * 60_000);
    expect(
      ENVIRONMENT_JOB_POLL_MAX_ATTEMPTS * ENVIRONMENT_JOB_POLL_INTERVAL_MS
    ).toBeGreaterThanOrEqual(ENVIRONMENT_JOB_POLL_MAX_MS);
  });

  it("treats queued and running as active, every other status as terminal", () => {
    expect(isJobActive("queued")).toBe(true);
    expect(isJobActive("running")).toBe(true);
    expect(isJobActive("succeeded")).toBe(false);
    expect(isJobActive("passed")).toBe(false);
    expect(isJobActive("failed")).toBe(false);
  });

  it("names every job outcome", () => {
    expect(jobOutcome("queued").label).toBe("Queued");
    expect(jobOutcome("running").label).toBe("Running");
    expect(jobOutcome("succeeded")).toEqual({ label: "Succeeded", variant: "success" });
    expect(jobOutcome("passed")).toEqual({ label: "Passed", variant: "success" });
    expect(jobOutcome("failed")).toEqual({ label: "Failed", variant: "error" });
  });

  it("announces each state, with a failure's error", () => {
    expect(jobAnnouncement("build", "queued")).toBe("Build queued.");
    expect(jobAnnouncement("test", "running")).toBe("Test running.");
    expect(jobAnnouncement("build", "succeeded")).toBe("Build succeeded.");
    expect(jobAnnouncement("test", "passed")).toBe("Test passed.");
    expect(jobAnnouncement("test", "failed")).toBe("Test failed.");
    expect(jobAnnouncement("build", "failed", "apt-get exited 100")).toBe(
      "Build failed: apt-get exited 100"
    );
  });

  it("labels the buttons by their job's state", () => {
    expect(jobButtonLabel("build", null, false)).toBe("Build");
    expect(jobButtonLabel("build", null, true)).toBe("Starting build…");
    expect(jobButtonLabel("build", "queued", false)).toBe("Build queued…");
    expect(jobButtonLabel("build", "running", false)).toBe("Building…");
    expect(jobButtonLabel("test", null, false)).toBe("Test");
    expect(jobButtonLabel("test", null, true)).toBe("Starting test…");
    expect(jobButtonLabel("test", "queued", false)).toBe("Test queued…");
    expect(jobButtonLabel("test", "running", false)).toBe("Testing…");
  });

  it("formats a finished job's duration", () => {
    const start = "2026-10-13T10:00:00Z";
    expect(jobDuration(start, "2026-10-13T10:00:45Z")).toBe("45s");
    expect(jobDuration(start, "2026-10-13T10:03:12Z")).toBe("3m 12s");
    expect(jobDuration(start, "2026-10-13T11:02:00Z")).toBe("1h 2m");
    expect(jobDuration(start, null)).toBeNull();
    expect(jobDuration(null, "2026-10-13T10:00:45Z")).toBeNull();
  });

  it("backs off exponentially after failed reads, capped", () => {
    expect(jobPollDelay(0)).toBe(2_000);
    expect(jobPollDelay(1)).toBe(4_000);
    expect(jobPollDelay(2)).toBe(8_000);
    expect(jobPollDelay(3)).toBe(16_000);
    expect(jobPollDelay(4)).toBe(ENVIRONMENT_JOB_POLL_BACKOFF_MAX_MS);
    expect(jobPollDelay(20)).toBe(ENVIRONMENT_JOB_POLL_BACKOFF_MAX_MS);
  });

  it("orders instants by time, not by their spelling", () => {
    expect(isOlder("2026-10-13T10:00:00Z", "2026-10-13T11:00:00Z")).toBe(true);
    // The same instant spelled two ways: neither is older.
    expect(isOlder("2026-10-13T06:00:00-04:00", "2026-10-13T10:00:00Z")).toBe(false);
    expect(isOlder("2026-10-13T10:00:00Z", "2026-10-13T06:00:00-04:00")).toBe(false);
    // 11:30Z is not older than 10:15Z, though its spelling sorts first.
    expect("2026-10-13T09:30:00-02:00" < "2026-10-13T10:15:00Z").toBe(true);
    expect(isOlder("2026-10-13T09:30:00-02:00", "2026-10-13T10:15:00Z")).toBe(false);
  });

  it("falls back to the raw value for a status or check it does not know", () => {
    expect(imageBadge("pruned")).toEqual({ label: "pruned", variant: "muted" });
    expect(testBadge("flaky")).toEqual({ label: "flaky", variant: "muted" });
    expect(jobOutcome("cancelled")).toEqual({ label: "cancelled", variant: "muted" });
    expect(jobAnnouncement("build", "cancelled")).toBe("Build: cancelled.");
    expect(checkKindLabel("network")).toBe("network");
    expect(checkKindLabel("tool")).toBe("Tool");
    expect(isJobActive("cancelled")).toBe(false);
  });
});
