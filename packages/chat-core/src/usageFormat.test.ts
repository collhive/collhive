import type { UsageOut } from "@collhive/types";
import { describe, expect, it } from "vitest";
import {
  formatCostUsd,
  formatTokenCount,
  usageFigures,
  usageLine,
  usageModels,
  usageSplit,
} from "./usageFormat";

const usage = (over: Partial<UsageOut> = {}): UsageOut => ({
  input_tokens: 2000,
  output_tokens: 400,
  total_tokens: 2400,
  tokens_partial: false,
  ...over,
});

describe("formatCostUsd", () => {
  it("shows three decimals under $1", () => {
    expect(formatCostUsd("0.01234567")).toBe("$0.012");
    expect(formatCostUsd("0.9996")).toBe("$1.00");
    expect(formatCostUsd("0.5")).toBe("$0.500");
  });
  it("shows two decimals from $1", () => {
    expect(formatCostUsd("1")).toBe("$1.00");
    expect(formatCostUsd("12.3456")).toBe("$12.35");
    expect(formatCostUsd("1234.5")).toBe("$1234.50");
  });
  it("never rounds a real cost down to nothing", () => {
    expect(formatCostUsd("0.0002")).toBe("< $0.001");
    expect(formatCostUsd("0")).toBe("$0.000");
  });
  it("accepts a number", () => {
    expect(formatCostUsd(0.0125)).toBe("$0.013");
  });
});

describe("formatTokenCount", () => {
  it("is exact under a thousand and compact above", () => {
    expect(formatTokenCount(0)).toBe("0");
    expect(formatTokenCount(840)).toBe("840");
    expect(formatTokenCount(2400)).toBe("2.4k");
    expect(formatTokenCount(38_000)).toBe("38k");
    expect(formatTokenCount(1_250_000)).toBe("1.3M");
  });
  it("rounds first, then picks the unit, at every boundary", () => {
    expect(formatTokenCount(999)).toBe("999");
    expect(formatTokenCount(1000)).toBe("1k");
    expect(formatTokenCount(9950)).toBe("10k");
    expect(formatTokenCount(99_499)).toBe("99k");
    expect(formatTokenCount(999_499)).toBe("999k");
    expect(formatTokenCount(999_500)).toBe("1.0M");
    expect(formatTokenCount(1_000_000)).toBe("1.0M");
    expect(formatTokenCount(9_950_000)).toBe("10M");
  });
});

describe("usageLine", () => {
  it("is tokens only when the viewer has no cost and no model", () => {
    expect(usageLine(usage())).toBe("2.4k tokens");
  });
  it("adds the estimated cost with the approximate sign", () => {
    expect(usageLine(usage({ cost_usd: "0.01200000", cost_partial: false }))).toBe(
      "2.4k tokens · ≈ $0.012"
    );
  });
  it("says partial when the cost leaves something out", () => {
    expect(usageLine(usage({ cost_usd: "0.01200000", cost_partial: true }))).toBe(
      "2.4k tokens · ≈ $0.012 (partial)"
    );
  });
  it("reads an unknown cost as an approximate unknown", () => {
    expect(usageLine(usage({ cost_usd: null, cost_partial: true }))).toBe("2.4k tokens · ≈ ?");
  });
  it("treats a cost null with no partial flag as absent (no Cost box)", () => {
    expect(usageLine(usage({ cost_usd: null, cost_partial: null }))).toBe("2.4k tokens");
  });
  it("marks unmeasured tokens", () => {
    expect(usageLine(usage({ tokens_partial: true }))).toBe("2.4k+ tokens");
  });
  it("puts the distinct models first, in call order, joined with +", () => {
    const models = ["opus 4", "deepseek 4.1 flash"];
    expect(usageLine(usage({ models, cost_usd: "0.002", cost_partial: false }))).toBe(
      "opus 4 + deepseek 4.1 flash · 2.4k tokens · ≈ $0.002"
    );
  });
  it("shows any combination: model alone, cost alone, model and cost", () => {
    const models = ["opus 4"];
    expect(usageLine({ models, tokens_partial: false })).toBe("opus 4");
    expect(usageLine({ models: [], cost_usd: "0.002", cost_partial: false })).toBe("≈ $0.002");
    expect(usageLine({ models, cost_usd: "0.002", cost_partial: false })).toBe("opus 4 · ≈ $0.002");
  });
  it("is empty when nothing was sent to show", () => {
    expect(usageLine({ models: [], tokens_partial: false })).toBe("");
  });
});

describe("usageModels / usageSplit / usageFigures", () => {
  it("passes the names through, none without the field", () => {
    expect(usageModels(usage({ models: ["a", "b"] }))).toEqual(["a", "b"]);
    expect(usageModels({ tokens_partial: false })).toEqual([]);
  });
  it("gives the in/out split only with the token counts", () => {
    expect(usageSplit(usage({ input_tokens: 38_000, output_tokens: 637 }))).toBe(
      "38k in / 637 out"
    );
    expect(usageSplit({ tokens_partial: false })).toBeUndefined();
  });
  it("formats the figures of a row on its own", () => {
    expect(usageFigures({ tokens: 3000, cost: "0.021", costPartial: false })).toBe(
      "3k tokens · ≈ $0.021"
    );
    expect(usageFigures({ cost: "0.5", costPartial: false })).toBe("≈ $0.500");
    expect(usageFigures({})).toBe("");
  });
  it("never renders NaN or undefined for a missing field", () => {
    for (const u of [
      { tokens_partial: false },
      { tokens_partial: false, cost_partial: false },
      { tokens_partial: false, models: ["m"], cost_usd: "0.5", cost_partial: false },
    ] as UsageOut[]) {
      expect(usageLine(u)).not.toMatch(/NaN|undefined|null/);
    }
  });
});
