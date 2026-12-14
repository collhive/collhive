import { describe, expect, it } from "vitest";
import {
  parseCronToPreset,
  presetToCron,
  type SchedulePreset,
  switchPresetKind,
  WEEKDAYS,
  WEEKENDS,
} from "./scheduleCron";

describe("parseCronToPreset", () => {
  it("reads weekdays at 09:00 as Weekly Mon-Fri", () => {
    expect(parseCronToPreset("0 9 * * 1-5")).toEqual({
      kind: "weekly",
      days: [1, 2, 3, 4, 5],
      time: "09:00",
    });
  });

  it("reads a fixed day of month as Monthly", () => {
    expect(parseCronToPreset("30 7 15 * *")).toEqual({ kind: "monthly", day: 15, time: "07:30" });
  });

  it("reads every day as Daily", () => {
    expect(parseCronToPreset("5 18 * * *")).toEqual({ kind: "daily", time: "18:05" });
  });

  it("treats 7 as Sunday and accepts an explicit list", () => {
    expect(parseCronToPreset("0 9 * * 1,2,3,4,5")).toEqual(parseCronToPreset("0 9 * * 1-5"));
    expect(parseCronToPreset("0 9 * * 7")).toEqual({ kind: "weekly", days: [0], time: "09:00" });
  });

  it.each([
    "*/15 * * * *",
    "0 9 * 6 *",
    "0 9 1 * 1",
    "0 9 * * MON",
    "0 9 * * 1-5/2",
    "0 24 * * *",
    "0 9 32 * *",
    "0 9 * *",
    "",
  ])("keeps %j as Custom with the raw text", (cron) => {
    expect(parseCronToPreset(cron)).toEqual({ kind: "custom", cron: cron.trim() });
  });
});

describe("presetToCron", () => {
  it("writes each preset as a 5-field cron", () => {
    expect(presetToCron({ kind: "daily", time: "09:00" })).toBe("0 9 * * *");
    expect(presetToCron({ kind: "weekly", days: WEEKDAYS, time: "09:00" })).toBe("0 9 * * 1-5");
    expect(presetToCron({ kind: "weekly", days: WEEKENDS, time: "10:30" })).toBe("30 10 * * 0,6");
    expect(presetToCron({ kind: "weekly", days: [1, 3], time: "08:00" })).toBe("0 8 * * 1,3");
    expect(presetToCron({ kind: "monthly", day: 31, time: "23:59" })).toBe("59 23 31 * *");
    expect(presetToCron({ kind: "custom", cron: "  0 0 * * 0 " })).toBe("0 0 * * 0");
  });

  it("writes nothing for an incomplete preset", () => {
    expect(presetToCron({ kind: "weekly", days: [], time: "09:00" })).toBe("");
    expect(presetToCron({ kind: "daily", time: "" })).toBe("");
    expect(presetToCron({ kind: "monthly", day: 0, time: "09:00" })).toBe("");
  });

  it("collapses all seven days to daily", () => {
    expect(presetToCron({ kind: "weekly", days: [0, 1, 2, 3, 4, 5, 6], time: "09:00" })).toBe(
      "0 9 * * *"
    );
  });
});

describe("round trips", () => {
  const presets: SchedulePreset[] = [
    { kind: "daily", time: "00:00" },
    { kind: "daily", time: "23:59" },
    { kind: "weekly", days: [1, 2, 3, 4, 5], time: "09:00" },
    { kind: "weekly", days: [0, 6], time: "11:15" },
    { kind: "weekly", days: [1, 3, 5], time: "08:00" },
    { kind: "weekly", days: [0], time: "06:00" },
    { kind: "monthly", day: 1, time: "09:00" },
    { kind: "monthly", day: 31, time: "07:30" },
    { kind: "custom", cron: "*/10 8-18 * * 1-5" },
  ];
  it.each(presets)("%j survives preset -> cron -> preset", (preset) => {
    expect(parseCronToPreset(presetToCron(preset))).toEqual(preset);
  });
});

describe("switchPresetKind", () => {
  it("keeps the time across presets", () => {
    const next = switchPresetKind({ kind: "daily", time: "07:45" }, "weekly");
    expect(next).toEqual({ kind: "weekly", days: WEEKDAYS, time: "07:45" });
    expect(switchPresetKind(next, "monthly")).toEqual({ kind: "monthly", day: 1, time: "07:45" });
  });

  it("carries the current cron into Custom", () => {
    expect(switchPresetKind({ kind: "weekly", days: [1], time: "09:00" }, "custom")).toEqual({
      kind: "custom",
      cron: "0 9 * * 1",
    });
  });

  it("starts a preset from 09:00 when leaving Custom", () => {
    expect(switchPresetKind({ kind: "custom", cron: "*/5 * * * *" }, "daily")).toEqual({
      kind: "daily",
      time: "09:00",
    });
  });
});
