/**
 * Regression test for check-colors.cjs's FORBIDDEN rule set. This rule set has already produced real
 * false positives twice — an unscoped 3-digit-hex rule
 * matched issue/PR references in prose, and an unscoped
 * hsl()-literal rule matched the English phrase "not an hsl() string" —
 * both caught only by eyeballing `node check-colors.cjs`'s own output,
 * not by any test. This file pins both the true positives (including
 * the two 3-digit-hex shapes the base quote-delimited rule still missed
 * — a hex embedded in a CSS shorthand string, and a Tailwind arbitrary-
 * value bracket) and the false-positive dodges, against the REAL rule
 * set (imported from check-colors.cjs, not a hand-copied duplicate).
 */
import { describe, expect, it } from "vitest";

// biome-ignore lint/suspicious/noExplicitAny: check-colors.cjs is a CommonJS script with no type declarations; this test only needs its runtime shape.
const checkColors = require("./check-colors.cjs") as any;
const findForbiddenInLine: (line: string) => string[] = checkColors.findForbiddenInLine;

describe("check-colors.cjs FORBIDDEN rules — true positives", () => {
  it.each([
    ["--color-slate reference", 'background: "var(--color-slate)"'],
    ["Tailwind default-palette utility", 'className="bg-slate-500 text-zinc-600"'],
    ["text-white utility", 'className="text-white"'],
    ["bg-white utility", 'className="bg-white"'],
    ["border-white utility", 'className="border-white/40"'],
    ["6-digit hex literal", 'color: "#C8AB6B"'],
    ["3-digit hex literal (whole-string)", 'const c = "#fff";'],
    // The two shapes the base quote-delimited 3-digit rule missed — a hex embedded in a CSS
    // shorthand string, and a Tailwind arbitrary-value bracket.
    ["3-digit hex literal, embedded in a CSS shorthand string", 'border: "1px solid #fff"'],
    ["3-digit hex literal, Tailwind arbitrary value", 'className="bg-[#fff]"'],
    ["hsl() literal", "color: hsl(200, 50%, 28%)"],
    ["hsla() literal", "color: hsla(200, 50%, 28%, 0.5)"],
    ["CSS colour keyword literal", 'color: "white"'],
    ["rgb() colour literal", 'background: "rgb(92, 143, 191)"'],
  ])("flags: %s", (_label, line) => {
    expect(findForbiddenInLine(line).length).toBeGreaterThan(0);
  });
});

describe("check-colors.cjs FORBIDDEN rules — false-positive dodges (shapes a naive rule would flag)", () => {
  it.each([
    ["a bare issue/PR reference in prose", "to #297."],
    [
      "hsl() named in an error-message string, not called",
      'throw new Error("not an hsl() string")',
    ],
    ["pure black rgb() (decorative, exempt)", 'background: "rgb(0, 0, 0)"'],
  ])("does not flag: %s", (_label, line) => {
    expect(findForbiddenInLine(line)).toEqual([]);
  });
});
