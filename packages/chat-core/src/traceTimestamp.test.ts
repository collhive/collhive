import { afterEach, describe, expect, it } from "vitest";
import { formatTraceTimestamp, pad2 } from "./traceTimestamp";

// No Node types in this package: the one place the test touches the process environment.
const env = (globalThis as unknown as { process: { env: Record<string, string | undefined> } })
  .process.env;

describe("formatTraceTimestamp", () => {
  const originalTz = env.TZ;
  afterEach(() => {
    if (originalTz === undefined) delete env.TZ;
    else env.TZ = originalTz;
  });

  it("converts a UTC instant into a fixed viewer timezone", () => {
    env.TZ = "Asia/Kolkata"; // UTC+5:30, no DST
    expect(formatTraceTimestamp("2026-11-12T08:37:32Z")).toBe("12 Nov 2026, 14:07:32");
    env.TZ = "Pacific/Auckland"; // crosses the date line: next day
    expect(formatTraceTimestamp("2026-11-12T12:00:05+00:00")).toBe("13 Nov 2026, 01:00:05");
  });

  it("builds 'D Mon YYYY, HH:MM:SS' in the viewer's local time", () => {
    // A local-time constructor, so the expectation holds in any timezone.
    const local = new Date(2026, 10, 12, 14, 7, 32);
    expect(formatTraceTimestamp(local.toISOString())).toBe("12 Nov 2026, 14:07:32");
  });

  it("zero-pads the clock but not the day", () => {
    const local = new Date(2026, 0, 3, 4, 5, 6);
    expect(formatTraceTimestamp(local.toISOString())).toBe("3 Jan 2026, 04:05:06");
  });

  it("is empty for an absent or unparseable instant", () => {
    expect(formatTraceTimestamp(undefined)).toBe("");
    expect(formatTraceTimestamp(null)).toBe("");
    expect(formatTraceTimestamp("")).toBe("");
    expect(formatTraceTimestamp("not a date")).toBe("");
  });

  it("pad2 pads to two digits", () => {
    expect(pad2(7)).toBe("07");
    expect(pad2(12)).toBe("12");
  });
});
