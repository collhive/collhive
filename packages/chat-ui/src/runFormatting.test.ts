import { describe, expect, it } from "vitest";
import {
  formatRunDateOnly,
  formatRunDateTime,
  formatStatusLabel,
  formatTokenUsage,
  isOkStatus,
  isRunningStatus,
  runStatusColorToken,
} from "./runFormatting";

describe("formatRunDateOnly", () => {
  it("formats without a time component", () => {
    expect(formatRunDateOnly("2026-08-24T09:00:00Z")).toMatch(/^Mon 24 Aug$/);
  });
});

describe("formatRunDateTime", () => {
  it("formats with a 24-hour time component, plain-space separator by default", () => {
    expect(formatRunDateTime("2026-08-24T09:05:00Z")).toMatch(/^Mon 24 Aug 09:05$/);
  });

  it("accepts a custom separator (AutomationRunHistoryRow's own middle-dot shape)", () => {
    expect(formatRunDateTime("2026-08-24T09:05:00Z", " · ")).toBe("Mon 24 Aug · 09:05");
  });
});

describe("formatStatusLabel — the canonical, full 9-value mapping", () => {
  it.each([
    ["success", "ok"],
    ["rbac_denied", "rbac denied"],
    ["policy_blocked", "policy blocked"],
    ["clarification", "needs clarification"],
    ["autonomy_denied", "autonomy denied"],
    ["paused_reconsent", "paused"],
    ["error", "error"],
    ["running", "running"],
    ["some_future_status", "some_future_status"],
  ])("%s -> %s", (status, expected) => {
    expect(formatStatusLabel(status)).toBe(expected);
  });
});

describe("isOkStatus / isRunningStatus / runStatusColorToken", () => {
  it("success is ok and green", () => {
    expect(isOkStatus("success")).toBe(true);
    expect(isRunningStatus("success")).toBe(false);
    expect(runStatusColorToken("success")).toBe("var(--color-success)");
  });

  it("running is neither ok NOR error-colored", () => {
    expect(isOkStatus("running")).toBe(false);
    expect(isRunningStatus("running")).toBe(true);
    expect(runStatusColorToken("running")).not.toBe("var(--color-error)");
    expect(runStatusColorToken("running")).toBe("var(--color-accent-text)");
  });

  it("a genuine failure is error-colored", () => {
    expect(runStatusColorToken("error")).toBe("var(--color-error)");
    expect(runStatusColorToken("rbac_denied")).toBe("var(--color-error)");
  });
});

describe("formatTokenUsage", () => {
  it("formats under 1000 as a plain count", () => {
    expect(formatTokenUsage({ input_tokens: 100, output_tokens: 50 })).toBe("150 tokens");
  });

  it("formats 1000+ with one decimal and a k suffix", () => {
    expect(formatTokenUsage({ input_tokens: 10000, output_tokens: 2400 })).toBe("12.4k tokens");
  });

  it("returns null for no usage", () => {
    expect(formatTokenUsage(null)).toBeNull();
    expect(formatTokenUsage(undefined)).toBeNull();
  });

  it("returns null rather than '0 tokens' for a zero total", () => {
    expect(formatTokenUsage({ input_tokens: 0, output_tokens: 0 })).toBeNull();
  });
});
