import { describe, expect, it } from "vitest";
import { READ_FAILING_NOTICE_MS, readRetryDelayMs, sendHeldReason } from "./readRetry";

describe("read retry", () => {
  it("backs off 1 s, 2 s, 4 s, then every 10 s", () => {
    expect([0, 1, 2, 3, 4, 50].map(readRetryDelayMs)).toEqual([
      1000, 2000, 4000, 10000, 10000, 10000,
    ]);
  });
  it("names the failure only once it has lasted", () => {
    expect(READ_FAILING_NOTICE_MS).toBe(3000);
    expect(sendHeldReason(false)).toMatch(/^Refreshing/);
    expect(sendHeldReason(true)).toBe("Can't refresh this conversation. Retrying…");
  });
});
