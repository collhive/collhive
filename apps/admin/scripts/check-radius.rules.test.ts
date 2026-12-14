/**
 * Regression test for check-radius.cjs's FORBIDDEN rule set (widened for the suffix-less `rounded` utility and
 * inline `borderRadius:` styles). Mirrors check-colors.rules.test.ts's
 * own pattern — imports the REAL detection function
 * (findForbiddenInLine, from the .cjs script itself, not a hand-copied
 * duplicate) and drives it against synthetic line fixtures.
 */
import { describe, expect, it } from "vitest";

// biome-ignore lint/suspicious/noExplicitAny: check-radius.cjs is a CommonJS script with no type declarations; this test only needs its runtime shape.
const checkRadius = require("./check-radius.cjs") as any;
const findForbiddenInLine: (line: string) => string[] = checkRadius.findForbiddenInLine;

describe("check-radius.cjs FORBIDDEN rules — true positives (proven red on a synthetic offender)", () => {
  it.each([
    ["rounded-sm utility", 'className="rounded-sm px-2 py-1"'],
    ["rounded-md utility", 'className="rounded-md px-2 py-1"'],
    ["rounded-lg utility", 'className="w-full rounded-lg px-3.5 py-2.5"'],
    ["rounded-xl utility", 'className="rounded-xl border p-4"'],
    ["rounded-2xl utility", 'className="rounded-2xl border p-4"'],
    ["rounded-3xl utility", 'className="rounded-3xl border p-4"'],
    ["rounded-full utility", 'className="rounded-full px-2.5 py-0.5 text-xs"'],
    // The suffix-less `rounded` utility (57
    // occurrences across 27 files survived the original sweep/lint,
    // which only matched `rounded-{sm,md,lg,xl,2xl,3xl}`).
    ["bare rounded utility (no suffix)", 'className="rounded p-2 transition-colors"'],
    [
      "bare rounded utility mixed with other classes",
      'className="flex items-center gap-1 rounded px-1.5 py-0.5 text-xs"',
    ],
    // An inline `style={{ borderRadius: ... }}`
    // bypasses every Tailwind-class rule above entirely
    // (Combobox.tsx set borderRadius: "0.5rem" this way).
    ["inline borderRadius style (string value)", 'borderRadius: "0.5rem",'],
    ["inline borderRadius style (numeric non-zero value)", "borderRadius: 4,"],
  ])("flags: %s", (_label, line) => {
    expect(findForbiddenInLine(line).length).toBeGreaterThan(0);
  });
});

describe("check-radius.cjs FORBIDDEN rules — false-positive dodges", () => {
  it.each([
    [
      "rounded-none itself — the correct, sharp-cornered utility",
      'className="rounded-none px-2 py-1"',
    ],
    ["no rounding utility at all", 'className="flex items-center gap-2 px-2 py-1"'],
    [
      "a directional variant this repo doesn't use today isn't accidentally matched by the plain rounded-lg rule",
      'className="rounded-t-lg"',
    ],
    [
      "rounded-none is not caught by the new bare-rounded rule either — the (?!-) lookahead still holds",
      'className="rounded-none px-2 py-1"',
    ],
    [
      "a word merely CONTAINING 'rounded' (no boundary) is not a false hit",
      'className="unrounded-thing"',
    ],
  ])("does not flag: %s", (_label, line) => {
    expect(findForbiddenInLine(line)).toEqual([]);
  });
});

describe("check-radius.cjs FORBIDDEN rules — rounded-full stays single-counted (A)", () => {
  it("rounded-full is flagged by its OWN rule only, not double-counted by the widened bare-rounded rule", () => {
    expect(findForbiddenInLine('className="rounded-full px-2.5 py-0.5"')).toEqual([
      "rounded-full utility",
    ]);
  });
});
