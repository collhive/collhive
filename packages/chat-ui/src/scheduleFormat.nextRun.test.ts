import { describe, expect, it } from "vitest";
import { formatNextRunLabel } from "./scheduleFormat";

const NOW = new Date("2026-11-18T10:00:00Z"); // Wednesday
const f = (iso: string, now = NOW, tz = "UTC") => formatNextRunLabel(iso, now, "en-GB", tz);

describe("formatNextRunLabel", () => {
  it("same day: the time only", () => {
    expect(f("2026-11-18T19:00:00Z")?.short).toBe("19:00");
  });
  it("tomorrow: weekday and time", () => {
    expect(f("2026-11-19T09:00:00Z")?.short).toBe("Thu 09:00");
  });
  it("+6 days is still a weekday label, +7 is a date", () => {
    expect(f("2026-11-24T09:00:00Z")?.short).toBe("Tue 09:00");
    expect(f("2026-11-25T09:00:00Z")?.short).toBe("25 Nov");
  });
  it("full text for hover and screen readers", () => {
    expect(f("2026-11-23T09:00:00Z")?.full).toBe("Next run: Monday, 23 November 2026 at 09:00");
  });
  it("next year adds the year", () => {
    expect(f("2027-01-04T09:00:00Z")?.short).toBe("4 Jan 2027");
  });
  it("invalid date gives null", () => {
    expect(f("not-a-date")).toBeNull();
  });
  it("uses calendar days, not 24h windows", () => {
    // 23:30 now, a run at 00:30 the next day is "tomorrow", not "today"
    const late = new Date("2026-11-18T23:30:00Z");
    expect(f("2026-11-19T00:30:00Z", late)?.short).toBe("Thu 00:30");
  });
  it("respects the viewer's zone for the day boundary", () => {
    // 23:30Z on the 18th is already the 19th in Berlin (CET)
    expect(
      f("2026-11-19T08:00:00Z", new Date("2026-11-18T23:30:00Z"), "Europe/Berlin")?.short
    ).toBe("09:00");
  });
  it("DST week in Europe/Berlin (clocks go back on 25 Oct)", () => {
    const now = new Date("2026-10-24T23:30:00Z"); // 01:30 Sun 25 Oct, CEST
    // 23:30 CET on Sat 31 Oct: 6 calendar days on, though 6d 23h elapsed
    expect(f("2026-10-31T22:30:00Z", now, "Europe/Berlin")?.short).toBe("Sat 23:30");
    // 01:00 CET on Sun 1 Nov: 7 calendar days on
    expect(f("2026-11-01T00:00:00Z", now, "Europe/Berlin")?.short).toBe("1 Nov");
  });
  it("overdue: earlier today, last week and exactly now are all due", () => {
    const earlier = f("2026-11-18T08:00:00Z");
    expect(earlier?.short).toBe("due");
    expect(earlier?.due).toBe(true);
    expect(earlier?.full).toBe("Next run: due since Wednesday, 18 November 2026 at 08:00");
    expect(f("2026-11-11T09:00:00Z")?.short).toBe("due");
    expect(f("2026-11-18T10:00:00Z")?.short).toBe("due");
    expect(f("2026-11-18T10:00:01Z")?.short).toBe("10:00");
  });
  it("12-hour locales drop the leading zero", () => {
    const r = formatNextRunLabel("2026-11-19T04:00:00Z", NOW, "en-US", "UTC");
    expect(r?.short).toBe("Thu 4:00 AM");
    expect(r?.when).toBe("Thursday, November 19, 2026 at 4:00 AM");
  });
});
