import { describe, expect, it } from "vitest";
import {
  blockedReason,
  filtersFromParams,
  filtersToQueryString,
  MAX_RANGE_DAYS,
  rangeError,
  requestParams,
} from "./toolCallsSearch";

const NOW = new Date(2026, 9, 28, 12, 0, 0);
const f = (over: Partial<{ q: string; status: string; from: string; to: string }> = {}) => ({
  q: "",
  status: "",
  from: "",
  to: "",
  ...over,
});

describe("toolCallsSearch", () => {
  it("round-trips the filters through the query string and ignores junk", () => {
    const filters = f({ q: "a b", status: "error", from: "2026-10-01", to: "2026-10-20" });
    expect(filtersFromParams(new URLSearchParams(filtersToQueryString(filters)))).toEqual(filters);
    expect(filtersFromParams(new URLSearchParams("status=bogus&from=nope&to=2026-13-99"))).toEqual(
      f()
    );
  });

  it("allows 90 days inclusive, refuses 91 and an inverted range", () => {
    expect(rangeError(f({ from: "2026-07-31", to: "2026-10-28" }), NOW)).toBeNull(); // 90 days
    expect(rangeError(f({ from: "2026-07-30", to: "2026-10-28" }), NOW)).toContain(
      `${MAX_RANGE_DAYS} days`
    );
    expect(rangeError(f({ from: "2026-10-28", to: "2026-10-01" }), NOW)).not.toBeNull();
    expect(rangeError(f(), NOW)).toBeNull();
  });

  it("always sends the picker's window: local day starts, exclusive end, q trimmed", () => {
    const p = requestParams(f({ q: " x " }), NOW);
    expect(p.q).toBe("x");
    expect(p.from).toBe(new Date(2026, 8, 28).toISOString()); // 30 days before 2026-10-28
    expect(p.to).toBe(new Date(2026, 9, 29).toISOString()); // midnight after today
    const picked = requestParams(f({ from: "2026-07-31", to: "2026-10-28" }), NOW);
    const span = new Date(picked.to).getTime() - new Date(picked.from).getTime();
    expect(span).toBeLessThanOrEqual(MAX_RANGE_DAYS * 86_400_000);
  });

  it("blocks a 1-2 character search and a refused range, not a blank or 3 characters", () => {
    expect(blockedReason(f({ q: "ab" }), NOW)).toMatch(/at least 3/);
    expect(blockedReason(f({ q: "  " }), NOW)).toBeNull();
    expect(blockedReason(f({ q: "abc" }), NOW)).toBeNull();
    expect(blockedReason(f({ from: "2026-01-01" }), NOW)).toMatch(/90 days/);
  });
});
