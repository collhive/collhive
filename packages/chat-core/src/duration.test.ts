/** The one duration formatter every surface shares. */
import { describe, expect, it } from "vitest";
import { formatDuration, parseDurationHeader } from "./duration";

describe("formatDuration", () => {
  it.each([
    [1, "1 s"],
    [300, "1 s"],
    [1_000, "1 s"],
    [1_001, "2 s"],
    [45_000, "45 s"],
    [59_000, "59 s"],
    [60_000, "1 min"],
    [80_000, "1 min 20 s"],
    [3_599_000, "59 min 59 s"],
    [3_600_000, "1 h"],
    [3_720_000, "1 h 2 min"],
    [3_725_000, "1 h 2 min"],
    [7_200_000, "2 h"],
  ])("%d ms reads %s", (ms, words) => {
    expect(formatDuration(ms)).toBe(words);
  });

  it("reads 0 s for nothing left, a negative or a non-number", () => {
    expect(formatDuration(0)).toBe("0 s");
    expect(formatDuration(-5)).toBe("0 s");
    expect(formatDuration(Number.NaN)).toBe("0 s");
    expect(formatDuration(Number.POSITIVE_INFINITY)).toBe("0 s");
  });
});

describe("parseDurationHeader", () => {
  it.each([
    ["12s", 12_000],
    ["6m0s", 360_000],
    ["1.5s", 1_500],
    ["12ms", 12],
    ["1h2m3s", 3_723_000],
    [" 7s ", 7_000],
  ])("%s is %d ms", (value, ms) => {
    expect(parseDurationHeader(value)).toBe(ms);
  });

  it("leaves a timestamp or a bare number alone", () => {
    expect(parseDurationHeader("2026-10-12T10:00:12Z")).toBeNull();
    expect(parseDurationHeader("1739999999")).toBeNull();
    expect(parseDurationHeader("")).toBeNull();
    expect(parseDurationHeader("12 s")).toBeNull();
  });
});
