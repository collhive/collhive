/**
 * Tests for relativeTime — a pure
 * function with no collaborators, previously exercised only through its
 * "just now" branch (the one fixture `page.test.tsx` ever used a
 * literal `new Date().toISOString()` for). Extracted to its own module
 * (see this file's sibling) so it could also stop being exported off a
 * `page.tsx`, which `next build`'s page-export contract check forbids.
 */
import { describe, expect, it } from "vitest";
import { relativeTime } from "./relativeTime";

function isoMinutesAgo(minutes: number): string {
  return new Date(Date.now() - minutes * 60_000).toISOString();
}
function isoHoursAgo(hours: number): string {
  return isoMinutesAgo(hours * 60);
}
function isoDaysAgo(days: number): string {
  return isoHoursAgo(days * 24);
}

describe("relativeTime", () => {
  it('reads under a minute as "just now"', () => {
    expect(relativeTime(isoMinutesAgo(0))).toBe("just now");
  });

  it("singularizes exactly 1 minute", () => {
    expect(relativeTime(isoMinutesAgo(1))).toBe("1 minute ago");
  });

  it("pluralizes multiple minutes, under an hour", () => {
    expect(relativeTime(isoMinutesAgo(41))).toBe("41 minutes ago");
  });

  it("singularizes exactly 1 hour", () => {
    expect(relativeTime(isoHoursAgo(1))).toBe("1 hour ago");
  });

  it("pluralizes multiple hours, under a day", () => {
    expect(relativeTime(isoHoursAgo(9))).toBe("9 hours ago");
  });

  it("singularizes exactly 1 day", () => {
    expect(relativeTime(isoDaysAgo(1))).toBe("1 day ago");
  });

  it("pluralizes multiple days", () => {
    expect(relativeTime(isoDaysAgo(6))).toBe("6 days ago");
  });
});
