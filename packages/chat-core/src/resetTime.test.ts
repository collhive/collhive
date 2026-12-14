/**
 * A rate-limit reset in the viewer's words. Clock times are
 * built from LOCAL components (`new Date(y, m, d, h, min)`), so the
 * expectations hold in whatever zone the suite runs in.
 */
import { describe, expect, it } from "vitest";
import { formatResetWhen } from "./resetTime";

// 14 Oct 2026, 14:30 local.
const NOW = new Date(2026, 9, 14, 14, 30, 0);
const at = (y: number, mo: number, d: number, h = 0, mi = 0, s = 0) =>
  new Date(y, mo - 1, d, h, mi, s);
const iso = (d: Date) => d.toISOString();
const after = (ms: number) => new Date(NOW.getTime() + ms);

describe("formatResetWhen — from the backend's parsed reset_at", () => {
  it("a moment an hour or more away reads as a local clock time with the date", () => {
    expect(formatResetWhen("1792022400000", iso(at(2026, 10, 15)), NOW)).toEqual({
      text: "at 00:00 (15 Oct)",
      past: false,
    });
    expect(formatResetWhen("x", iso(at(2026, 10, 15, 9, 5)), NOW).text).toBe("at 09:05 (15 Oct)");
  });

  it("later today it says today instead of a date", () => {
    expect(formatResetWhen("x", iso(at(2026, 10, 14, 17, 30)), NOW).text).toBe("at 17:30 today");
  });

  it("another year names the year", () => {
    expect(formatResetWhen("x", iso(at(2027, 1, 15)), NOW).text).toBe("at 00:00 (15 Jan 2027)");
  });

  it("under an hour away it is relative", () => {
    expect(formatResetWhen("x", iso(after(12 * 60_000)), NOW)).toEqual({
      text: "in 12 min",
      past: false,
    });
    // The nearest minute, not always up.
    expect(formatResetWhen("x", iso(after(12 * 60_000 + 1)), NOW).text).toBe("in 12 min");
    expect(formatResetWhen("x", iso(after(60_500)), NOW).text).toBe("in 1 min");
    expect(formatResetWhen("x", iso(after(89_000)), NOW).text).toBe("in 1 min");
    expect(formatResetWhen("x", iso(after(91_000)), NOW).text).toBe("in 2 min");
    expect(formatResetWhen("x", iso(after(45_000)), NOW).text).toBe("in 45 s");
    expect(formatResetWhen("x", iso(after(59 * 60_000 + 59_000)), NOW).text).toBe("in 1 h");
  });

  it("exactly an hour away is a clock time", () => {
    expect(formatResetWhen("x", iso(after(3_600_000)), NOW).text).toBe("at 15:30 today");
  });

  it("a moment already past reads in the past tense, as a clock time", () => {
    expect(formatResetWhen("x", iso(at(2026, 10, 13, 22, 0)), NOW)).toEqual({
      text: "at 22:00 (13 Oct)",
      past: true,
    });
    expect(formatResetWhen("x", iso(after(-5_000)), NOW).past).toBe(true);
    expect(formatResetWhen("x", iso(NOW), NOW).past).toBe(true);
  });

  it("prefers reset_at over the raw value", () => {
    expect(formatResetWhen("12s", iso(at(2026, 10, 15)), NOW).text).toBe("at 00:00 (15 Oct)");
  });

  it("an unreadable reset_at falls back to the raw value", () => {
    expect(formatResetWhen("12s", "not a date", NOW).text).toBe("in 12 s");
    expect(formatResetWhen("soon", "", NOW).text).toBe("soon");
  });
});

describe("formatResetWhen — from a raw value alone (a row written before reset_at)", () => {
  it("epoch milliseconds", () => {
    expect(formatResetWhen(String(at(2026, 10, 15).getTime()), null, NOW).text).toBe(
      "at 00:00 (15 Oct)"
    );
  });

  it("epoch seconds", () => {
    expect(formatResetWhen(String(at(2026, 10, 15).getTime() / 1000), null, NOW).text).toBe(
      "at 00:00 (15 Oct)"
    );
  });

  it("the epoch boundaries: 1e12 is milliseconds, 1e9 is seconds", () => {
    const a = formatResetWhen("1000000000000", null, NOW);
    const b = formatResetWhen("1000000000", null, NOW);
    expect(a.text).toBe(b.text); // both are 2001-09-09T01:46:40Z
    expect(a.past).toBe(true);
  });

  it("RFC 3339 / ISO 8601, with and without a zone (none means UTC)", () => {
    const utc = new Date(Date.UTC(2026, 9, 20, 6, 0, 0));
    const expected = formatResetWhen("x", iso(utc), NOW).text;
    expect(expected).toMatch(/^at \d{2}:\d{2} \(\d{1,2} Oct\)$/);
    expect(formatResetWhen("2026-10-20T06:00:00Z", null, NOW).text).toBe(expected);
    expect(formatResetWhen("2026-10-20T06:00:00", null, NOW).text).toBe(expected);
    expect(formatResetWhen("2026-10-20 06:00:00", null, NOW).text).toBe(expected);
    expect(formatResetWhen("2026-10-20T02:00:00-04:00", null, NOW).text).toBe(expected);
  });

  it("an HTTP date", () => {
    expect(formatResetWhen("Tue, 20 Oct 2026 06:00:00 GMT", null, NOW).text).toBe(
      formatResetWhen("x", iso(new Date(Date.UTC(2026, 9, 20, 6, 0, 0))), NOW).text
    );
  });

  it("a Go duration counts from now", () => {
    expect(formatResetWhen("12s", null, NOW).text).toBe("in 12 s");
    expect(formatResetWhen("6m0s", null, NOW).text).toBe("in 6 min");
    expect(formatResetWhen("2h0m0s", null, NOW).text).toBe("in 2 h");
  });

  it("anything else is shown as sent", () => {
    for (const raw of ["soon", "12", "-5", "1e3", "2026", "Date.now()", ""]) {
      expect(formatResetWhen(raw, null, NOW)).toEqual({ text: raw, past: false });
    }
  });

  it("an overflow or an epoch in microseconds is shown as sent, never a date", () => {
    for (const raw of ["99999999999999999999", "1792022400000000"]) {
      const text = formatResetWhen(raw, null, NOW).text;
      expect(text).toBe(raw);
      expect(text).not.toMatch(/NaN|Invalid/);
    }
  });

  it("a new row never re-parses a value the backend rejected", () => {
    // `parsedByBackend`: the row has a reset_at map; this header is not in it.
    expect(formatResetWhen("12s", undefined, NOW, true)).toEqual({ text: "12s", past: false });
    expect(formatResetWhen("1792022400000", undefined, NOW, true).text).toBe("1792022400000");
    expect(formatResetWhen("1792022400000", iso(at(2026, 10, 15)), NOW, true).text).toBe(
      "at 00:00 (15 Oct)"
    );
  });

  it("an impossible calendar date is shown as sent", () => {
    expect(formatResetWhen("2026-13-45T99:99:00Z", null, NOW).text).toBe("2026-13-45T99:99:00Z");
  });
});
