// Scoping gate for the `@media (prefers-color-scheme: light)` block. tokens.contrast.test.ts already proves the media
// block's DECLARATIONS never drift from `:root[data-theme="light"]`'s —
// this file proves the media block's SELECTOR is scoped correctly, which
// the values-only test cannot catch: there was once a scoping bug (the selector
// matched an ABSENT `data-theme` attribute, so it fired on every consumer
// of this shared file that never sets the attribute at all — then the
// dark-pinned apps/web, Electron, packages/chat-ui — repainting them light
// under any light-preference OS) that left every declared value correct.
// Apps/web writes the literal attribute too; Electron
// (until it gets the switch) is the consumer that still never sets it.
//
// Parses the REAL selectors out of tokens.css (not a hand-copied snapshot)
// and evaluates them against a tiny attribute-selector matcher supporting
// exactly the two constructs this file's selectors use — `[attr="value"]`
// and `:not([attr="value"])` — so a regression back to the old `:not()`
// scoping (or any other selector that happens to match an absent
// attribute) fails this test even if every custom-property VALUE is still
// byte-correct.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const __dirname = dirname(fileURLToPath(import.meta.url));
const TOKENS_CSS_PATH = join(__dirname, "tokens.css");
const tokensCssSource = readFileSync(TOKENS_CSS_PATH, "utf-8");

function stripComments(css: string): string {
  return css.replace(/\/\*[\s\S]*?\*\//g, "");
}

const cleaned = stripComments(tokensCssSource);

/** Finds `needle {` and returns the selector immediately before it (the
 * whole line/run of non-brace text) plus the byte offset of the `{`. */
function findRuleAfter(css: string, fromIndex: number): { selector: string; braceIndex: number } {
  const braceIndex = css.indexOf("{", fromIndex);
  if (braceIndex === -1) throw new Error("tokens.css: no rule found after the given index");
  // Walk back from the brace to the end of the previous rule/block (a `}`
  // or `{`, or the start of the string) to isolate just this selector.
  let start = braceIndex;
  while (start > 0 && css[start - 1] !== "}" && css[start - 1] !== "{") start--;
  return { selector: css.slice(start, braceIndex).trim(), braceIndex };
}

// ── Locate the two selectors under test ─────────────────────────────────

const lightBlockMarker = ':root[data-theme="light"]';
const lightBlockIndex = cleaned.indexOf(lightBlockMarker);
if (lightBlockIndex === -1)
  throw new Error('tokens.css: :root[data-theme="light"] block not found');
const { selector: lightSelector } = findRuleAfter(cleaned, lightBlockIndex);

const mediaMarker = "@media (prefers-color-scheme: light)";
const mediaIndex = cleaned.indexOf(mediaMarker);
if (mediaIndex === -1)
  throw new Error("tokens.css: @media (prefers-color-scheme: light) block not found");
// The rule inside the media block is the FIRST `{` after the media
// query's own opening `{` — i.e. the second `{` after mediaIndex.
const mediaOpenBrace = cleaned.indexOf("{", mediaIndex);
const { selector: systemSelector } = findRuleAfter(cleaned, mediaOpenBrace + 1);

// ── A tiny matcher for exactly the two constructs these selectors use ───

interface AttrRequirement {
  attr: string;
  value: string;
  negated: boolean;
}

/** Parses `[data-theme="x"]` and `:not([data-theme="x"])` clauses out of a selector. */
function parseAttrRequirements(selector: string): AttrRequirement[] {
  const reqs: AttrRequirement[] = [];
  const notRe = /:not\(\[([\w-]+)="([^"]*)"\]\)/g;
  let stripped = selector;
  for (const m of selector.matchAll(notRe)) {
    reqs.push({ attr: m[1], value: m[2], negated: true });
    stripped = stripped.replace(m[0], "");
  }
  const posRe = /\[([\w-]+)="([^"]*)"\]/g;
  for (const m of stripped.matchAll(posRe)) {
    reqs.push({ attr: m[1], value: m[2], negated: false });
  }
  return reqs;
}

/** Does `selector` match a `:root` carrying `attrs`? Only `data-theme` is
 * exercised here; an attribute absent from `attrs` is treated as unset. */
function selectorMatches(selector: string, attrs: Record<string, string | undefined>): boolean {
  const reqs = parseAttrRequirements(selector);
  return reqs.every((req) => {
    const actual = attrs[req.attr];
    const equals = actual !== undefined && actual === req.value;
    return req.negated ? !equals : equals;
  });
}

const BARE_ROOT = {}; // no data-theme attribute at all — Electron, packages/chat-ui there

describe("tokens.css: the OS-light media block is scoped to the admin's explicit opt-in", () => {
  it('requires data-theme="system" literally — not "absent or anything but dark/light"', () => {
    const reqs = parseAttrRequirements(systemSelector);
    expect(reqs).toEqual([{ attr: "data-theme", value: "system", negated: false }]);
    // The historical bug: :not([data-theme="dark"])
    // :not([data-theme="light"]) also matches an ABSENT attribute. Assert
    // the selector contains no negation at all, so that shape can't recur.
    expect(systemSelector).not.toContain(":not(");
  });

  it("does NOT match a bare :root (no data-theme attribute) — the case a `:not()` selector got wrong", () => {
    expect(selectorMatches(systemSelector, BARE_ROOT)).toBe(false);
  });

  it('does NOT match data-theme="dark" or data-theme="light" — those always win over the OS', () => {
    expect(selectorMatches(systemSelector, { "data-theme": "dark" })).toBe(false);
    expect(selectorMatches(systemSelector, { "data-theme": "light" })).toBe(false);
  });

  it('matches ONLY data-theme="system"', () => {
    expect(selectorMatches(systemSelector, { "data-theme": "system" })).toBe(true);
  });
});

describe("tokens.css: no light-only rule ever applies to a bare :root", () => {
  it('the explicit light override (:root[data-theme="light"]) does not match a bare :root either', () => {
    const reqs = parseAttrRequirements(lightSelector);
    expect(reqs).toEqual([{ attr: "data-theme", value: "light", negated: false }]);
    expect(selectorMatches(lightSelector, BARE_ROOT)).toBe(false);
  });

  it("every selector in the file that carries a data-theme requirement requires a POSITIVE, non-empty value (never bare :root, never a pure negation)", () => {
    // Sweeps every rule selector in the file (not just the two above) for
    // any `data-theme`-scoped selector, and requires it to name at least
    // one positive value — closing the door on some future third block
    // reintroducing an absent-matching :not()-only scope.
    const selectorRe = /([^{}]+)\{/g;
    const dataThemeSelectors = [...cleaned.matchAll(selectorRe)]
      .map((m) => m[1].trim())
      .filter((sel) => sel.includes("data-theme"));
    expect(dataThemeSelectors.length).toBeGreaterThan(0);
    for (const sel of dataThemeSelectors) {
      const reqs = parseAttrRequirements(sel);
      const hasPositive = reqs.some((r) => !r.negated && r.value.length > 0);
      expect(selectorMatches(sel, BARE_ROOT)).toBe(false);
      expect(hasPositive).toBe(true);
    }
  });
});
