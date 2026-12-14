// A non-UTC zone is needed for the DST cap: vitest pins TZ to UTC (vitest.setup.ts), and a
// test file can set process.env.TZ after that setup runs - Node re-reads TZ on assignment.
process.env.TZ = "America/New_York";

import { describe, expect, it } from "vitest";
import { MAX_RANGE_DAYS, requestParams } from "./toolCallsSearch";

const f = (from: string, to: string) => ({ q: "", status: "", from, to });
const DAY = 86_400_000;

describe("requestParams across a DST change (America/New_York)", () => {
  it("runs in the zone under test", () => {
    expect(new Date(2026, 6, 1).getTimezoneOffset()).toBe(240); // EDT
    expect(new Date(2026, 11, 1).getTimezoneOffset()).toBe(300); // EST
  });

  it("caps a 90-day pick that crosses the fall-back hour at exactly 90 days", () => {
    // 2026-08-04 .. 2026-11-01 is 90 days inclusive; local midnight after is 90 d + 1 h later.
    const p = requestParams(f("2026-08-04", "2026-11-01"), new Date(2026, 10, 2));
    expect(new Date(p.to).getTime() - new Date(p.from).getTime()).toBe(MAX_RANGE_DAYS * DAY);
  });

  it("leaves a spring-forward span (an hour short) at local midnights", () => {
    const p = requestParams(f("2026-03-01", "2026-03-31"), new Date(2026, 3, 1));
    expect(p.from).toBe(new Date(2026, 2, 1).toISOString());
    expect(p.to).toBe(new Date(2026, 3, 1).toISOString());
  });
});
